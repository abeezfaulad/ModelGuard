"""Small local event store with an explicit model/version registry."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from pathlib import Path
from threading import RLock
from typing import Any


class EventConflictError(ValueError):
    """An identifier was reused for a different event payload."""


class RegistryConflictError(ValueError):
    """A model or version identifier was reused with different metadata."""


class SQLiteEventStore:
    """Persist model identities, predictions and delayed labels in local SQLite."""

    def __init__(self, database: str | Path = ":memory:") -> None:
        self._database_path = str(database)
        self._connection = sqlite3.connect(str(database), timeout=5.0, check_same_thread=False)
        if self._database_path != ":memory:":
            os.chmod(self._database_path, 0o600)
        self._connection.row_factory = sqlite3.Row
        self._lock = RLock()
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS workspaces (
                workspace_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workspace_memberships (
                issuer TEXT NOT NULL,
                subject TEXT NOT NULL,
                workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
                role TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                revoked_at TEXT,
                PRIMARY KEY(issuer, subject, workspace_id)
            );
            CREATE INDEX IF NOT EXISTS idx_workspace_memberships_workspace
                ON workspace_memberships(workspace_id, revoked_at, subject);
            CREATE TABLE IF NOT EXISTS api_credentials (
                credential_id TEXT PRIMARY KEY,
                key_hash TEXT NOT NULL UNIQUE,
                workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
                role TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT,
                revoked_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_api_credentials_workspace
                ON api_credentials(workspace_id, credential_id);
            CREATE TABLE IF NOT EXISTS api_rate_limits (
                subject_hash TEXT NOT NULL,
                window_bucket INTEGER NOT NULL,
                request_count INTEGER NOT NULL CHECK(request_count > 0),
                PRIMARY KEY(subject_hash, window_bucket)
            );
            CREATE INDEX IF NOT EXISTS idx_api_rate_limits_bucket
                ON api_rate_limits(window_bucket);
            CREATE TABLE IF NOT EXISTS security_audit_events (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
                occurred_at TEXT NOT NULL,
                actor_credential_id TEXT NOT NULL,
                action TEXT NOT NULL,
                target_id TEXT NOT NULL,
                details_json TEXT NOT NULL,
                previous_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL UNIQUE,
                UNIQUE(workspace_id, audit_id)
            );
            CREATE INDEX IF NOT EXISTS idx_security_audit_workspace
                ON security_audit_events(workspace_id, audit_id);
            CREATE TRIGGER IF NOT EXISTS security_audit_no_update
                BEFORE UPDATE ON security_audit_events
                BEGIN SELECT RAISE(ABORT, 'security audit events are append-only'); END;
            CREATE TRIGGER IF NOT EXISTS security_audit_no_delete
                BEFORE DELETE ON security_audit_events
                BEGIN SELECT RAISE(ABORT, 'security audit events are append-only'); END;
            CREATE TABLE IF NOT EXISTS models (
                model_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL DEFAULT 'default' REFERENCES workspaces(workspace_id),
                display_name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                metadata_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS model_versions (
                model_id TEXT NOT NULL REFERENCES models(model_id),
                version TEXT NOT NULL,
                created_at TEXT NOT NULL,
                metadata_json TEXT NOT NULL,
                PRIMARY KEY(model_id, version)
            );
            CREATE TABLE IF NOT EXISTS feature_schemas (
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                schema_version TEXT NOT NULL,
                schema_json TEXT NOT NULL,
                schema_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(model_id, model_version, schema_version),
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE TRIGGER IF NOT EXISTS feature_schemas_no_update
                BEFORE UPDATE ON feature_schemas
                BEGIN SELECT RAISE(ABORT, 'feature schemas are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS feature_schemas_no_delete
                BEFORE DELETE ON feature_schemas
                BEGIN SELECT RAISE(ABORT, 'feature schemas are immutable'); END;
            CREATE TABLE IF NOT EXISTS evaluation_contracts (
                workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
                model_id TEXT NOT NULL REFERENCES models(model_id),
                contract_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                canonical_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL,
                PRIMARY KEY(workspace_id, model_id, contract_id),
                UNIQUE(workspace_id, model_id, fingerprint)
            );
            CREATE TRIGGER IF NOT EXISTS evaluation_contracts_no_update
                BEFORE UPDATE ON evaluation_contracts
                BEGIN SELECT RAISE(ABORT, 'evaluation contracts are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS evaluation_contracts_no_delete
                BEFORE DELETE ON evaluation_contracts
                BEGIN SELECT RAISE(ABORT, 'evaluation contracts are immutable'); END;
            CREATE TABLE IF NOT EXISTS evaluation_runs (
                workspace_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                contract_fingerprint TEXT NOT NULL,
                performance_kind TEXT NOT NULL,
                metric_name TEXT NOT NULL,
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                labels_as_of TEXT NOT NULL,
                sample_count INTEGER NOT NULL CHECK(sample_count > 0),
                metrics_json TEXT NOT NULL,
                snapshot_fingerprint TEXT NOT NULL,
                cohort_fingerprint TEXT,
                attestation_key_id TEXT,
                attestation_fingerprint TEXT,
                evaluator_version TEXT,
                evaluator_image_digest TEXT,
                model_artifact_sha256 TEXT,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL,
                PRIMARY KEY(workspace_id, run_id),
                FOREIGN KEY(workspace_id, model_id, contract_fingerprint)
                    REFERENCES evaluation_contracts(workspace_id, model_id, fingerprint),
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE TRIGGER IF NOT EXISTS evaluation_runs_no_update
                BEFORE UPDATE ON evaluation_runs
                BEGIN SELECT RAISE(ABORT, 'evaluation runs are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS evaluation_runs_no_delete
                BEFORE DELETE ON evaluation_runs
                BEGIN SELECT RAISE(ABORT, 'evaluation runs are immutable'); END;
            CREATE TABLE IF NOT EXISTS prediction_events (
                event_id TEXT PRIMARY KEY,
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                prediction_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                prediction_json TEXT NOT NULL,
                confidence REAL,
                contract_fingerprint TEXT,
                cohort_member_fingerprint TEXT,
                features_json TEXT,
                schema_version TEXT,
                UNIQUE(model_id, prediction_id),
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE TABLE IF NOT EXISTS label_revisions (
                revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL REFERENCES prediction_events(event_id),
                label_json TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                source TEXT NOT NULL,
                idempotency_key TEXT
            );
            CREATE TABLE IF NOT EXISTS reference_profiles (
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                features_json TEXT NOT NULL,
                PRIMARY KEY(model_id, model_version, profile_id),
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE TABLE IF NOT EXISTS operational_events (
                event_id TEXT PRIMARY KEY,
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                component TEXT NOT NULL,
                status TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                latency_ms REAL,
                error_code TEXT,
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE INDEX IF NOT EXISTS idx_operational_model_time
                ON operational_events(model_id, model_version, occurred_at);
            CREATE TABLE IF NOT EXISTS investigations (
                investigation_id TEXT PRIMARY KEY,
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                created_at TEXT NOT NULL,
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                status TEXT NOT NULL,
                rationale TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE TABLE IF NOT EXISTS investigation_policies (
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                policy_id TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                created_at TEXT NOT NULL,
                policy_json TEXT NOT NULL,
                PRIMARY KEY(model_id, model_version, policy_id, policy_version),
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE TRIGGER IF NOT EXISTS investigation_policies_no_update
                BEFORE UPDATE ON investigation_policies
                BEGIN SELECT RAISE(ABORT, 'investigation policies are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS investigation_policies_no_delete
                BEFORE DELETE ON investigation_policies
                BEGIN SELECT RAISE(ABORT, 'investigation policies are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS investigations_no_update
                BEFORE UPDATE ON investigations
                BEGIN SELECT RAISE(ABORT, 'investigations are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS investigations_no_delete
                BEFORE DELETE ON investigations
                BEGIN SELECT RAISE(ABORT, 'investigations are immutable'); END;
            CREATE TABLE IF NOT EXISTS audit_events (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                details_json TEXT NOT NULL,
                previous_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL UNIQUE
            );
            CREATE INDEX IF NOT EXISTS idx_audit_model_order
                ON audit_events(model_id, model_version, audit_id);
            CREATE TRIGGER IF NOT EXISTS audit_events_no_update
                BEFORE UPDATE ON audit_events
                BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
            CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
                BEFORE DELETE ON audit_events
                BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
            CREATE INDEX IF NOT EXISTS idx_prediction_model_time
                ON prediction_events(model_id, occurred_at);
            CREATE INDEX IF NOT EXISTS idx_label_event
                ON label_revisions(event_id, revision_id);
            CREATE TABLE IF NOT EXISTS alert_events (
                alert_id TEXT PRIMARY KEY,
                investigation_id TEXT NOT NULL UNIQUE REFERENCES investigations(investigation_id),
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                created_at TEXT NOT NULL,
                severity TEXT NOT NULL CHECK(severity IN ('warning','degraded')),
                status TEXT NOT NULL CHECK(status IN ('open','acknowledged')),
                rationale TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                acknowledged_at TEXT,
                acknowledged_by TEXT,
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE INDEX IF NOT EXISTS idx_alert_model_status_time
                ON alert_events(model_id, model_version, status, created_at);
            CREATE TABLE IF NOT EXISTS retention_policies (
                workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
                data_class TEXT NOT NULL CHECK(data_class IN ('prediction_events','feature_payloads','operational_events')),
                policy_version TEXT NOT NULL,
                retention_days INTEGER NOT NULL CHECK(retention_days > 0),
                enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL,
                PRIMARY KEY(workspace_id, data_class, policy_version)
            );
            CREATE TABLE IF NOT EXISTS retention_holds (
                workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
                event_id TEXT NOT NULL,
                reason_code TEXT NOT NULL,
                created_at TEXT NOT NULL,
                created_by TEXT NOT NULL,
                released_at TEXT,
                released_by TEXT,
                PRIMARY KEY(workspace_id, event_id)
            );
            CREATE TABLE IF NOT EXISTS retention_deletion_batches (
                batch_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                data_class TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                cutoff TEXT NOT NULL,
                deleted_count INTEGER NOT NULL,
                identifier_digest TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        # Expand the historical retention data-class CHECK constraint without
        # discarding any immutable policy records from existing installations.
        retention_schema = self._connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='retention_policies'"
        ).fetchone()
        if retention_schema is not None and "feature_payloads" not in retention_schema["sql"]:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    "ALTER TABLE retention_policies RENAME TO retention_policies_legacy"
                )
                self._connection.execute("""
                    CREATE TABLE retention_policies (
                        workspace_id TEXT NOT NULL REFERENCES workspaces(workspace_id),
                        data_class TEXT NOT NULL CHECK(data_class IN (
                            'prediction_events','feature_payloads','operational_events'
                        )),
                        policy_version TEXT NOT NULL,
                        retention_days INTEGER NOT NULL CHECK(retention_days > 0),
                        enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
                        created_at TEXT NOT NULL,
                        created_by TEXT NOT NULL,
                        PRIMARY KEY(workspace_id, data_class, policy_version)
                    )
                """)
                self._connection.execute(
                    "INSERT INTO retention_policies SELECT * FROM retention_policies_legacy"
                )
                self._connection.execute("DROP TABLE retention_policies_legacy")
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
        # Migrate legacy databases without discarding model/event history.
        with self._lock, self._connection:
            model_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(models)")
            }
            if "workspace_id" not in model_columns:
                self._connection.execute(
                    "ALTER TABLE models ADD COLUMN workspace_id TEXT NOT NULL DEFAULT 'default'"
                )
            evaluation_run_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(evaluation_runs)")
            }
            if "model_artifact_sha256" not in evaluation_run_columns:
                self._connection.execute(
                    "ALTER TABLE evaluation_runs ADD COLUMN model_artifact_sha256 TEXT"
                )
            self._connection.execute(
                "INSERT OR IGNORE INTO workspaces(workspace_id, name, created_at) "
                "VALUES ('default', 'Default workspace', '1970-01-01T00:00:00Z')"
            )
            event_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(prediction_events)")
            }
            if "contract_fingerprint" not in event_columns:
                self._connection.execute(
                    "ALTER TABLE prediction_events ADD COLUMN contract_fingerprint TEXT"
                )
            if "cohort_member_fingerprint" not in event_columns:
                self._connection.execute(
                    "ALTER TABLE prediction_events ADD COLUMN cohort_member_fingerprint TEXT"
                )
            if "features_json" not in event_columns:
                self._connection.execute(
                    "ALTER TABLE prediction_events ADD COLUMN features_json TEXT"
                )
            if "schema_version" not in event_columns:
                self._connection.execute(
                    "ALTER TABLE prediction_events ADD COLUMN schema_version TEXT"
                )
            label_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(label_revisions)")
            }
            if "idempotency_key" not in label_columns:
                self._connection.execute(
                    "ALTER TABLE label_revisions ADD COLUMN idempotency_key TEXT"
                )
            self._connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_label_revision_idempotency "
                "ON label_revisions(event_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            run_columns = {
                row["name"] for row in self._connection.execute("PRAGMA table_info(evaluation_runs)")
            }
            if "cohort_fingerprint" not in run_columns:
                self._connection.execute(
                    "ALTER TABLE evaluation_runs ADD COLUMN cohort_fingerprint TEXT"
                )
            if "attestation_key_id" not in run_columns:
                self._connection.execute(
                    "ALTER TABLE evaluation_runs ADD COLUMN attestation_key_id TEXT"
                )
            if "attestation_fingerprint" not in run_columns:
                self._connection.execute(
                    "ALTER TABLE evaluation_runs ADD COLUMN attestation_fingerprint TEXT"
                )
            if "evaluator_version" not in run_columns:
                self._connection.execute(
                    "ALTER TABLE evaluation_runs ADD COLUMN evaluator_version TEXT"
                )
            if "evaluator_image_digest" not in run_columns:
                self._connection.execute(
                    "ALTER TABLE evaluation_runs ADD COLUMN evaluator_image_digest TEXT"
                )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_models_workspace ON models(workspace_id, model_id)"
            )

        # Backfill alert records for pre-existing warning/degraded investigations.
        with self._lock, self._connection:
            prior_alerts = self._connection.execute(
                "SELECT investigation_id, model_id, model_version, created_at, status, "
                "rationale, evidence_json FROM investigations "
                "WHERE status IN ('warning', 'degraded')"
            ).fetchall()
            for item in prior_alerts:
                alert_id = "alert-" + hashlib.sha256(
                    item["investigation_id"].encode("utf-8")
                ).hexdigest()[:32]
                self._connection.execute(
                    "INSERT OR IGNORE INTO alert_events "
                    "(alert_id, investigation_id, model_id, model_version, created_at, "
                    "severity, status, rationale, evidence_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                    (alert_id, item["investigation_id"], item["model_id"],
                     item["model_version"], item["created_at"], item["status"],
                     item["rationale"], item["evidence_json"]),
                )

        # Upgrade databases created before the registry existed. Preserve historical
        # events by deriving only the model/version identities already present.
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO models(model_id, display_name, created_at, metadata_json) "
                "SELECT model_id, model_id, MIN(occurred_at), '{}' "
                "FROM prediction_events GROUP BY model_id"
            )
            self._connection.execute(
                "INSERT OR IGNORE INTO model_versions(model_id, version, created_at, metadata_json) "
                "SELECT model_id, model_version, MIN(occurred_at), '{}' "
                "FROM prediction_events GROUP BY model_id, model_version"
            )

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def consume_rate_limit(
        self, *, subject_hash: str, window_bucket: int, limit: int,
    ) -> int:
        """Atomically increment a fixed-window request counter and return its count."""
        if not re.fullmatch(r"[a-f0-9]{64}", subject_hash):
            raise ValueError("rate-limit subject must be a SHA-256 digest")
        if window_bucket < 0 or limit < 1:
            raise ValueError("rate-limit window and limit must be positive")
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._connection.execute(
                "INSERT INTO api_rate_limits(subject_hash, window_bucket, request_count) "
                "VALUES (?, ?, 1) ON CONFLICT(subject_hash, window_bucket) "
                "DO UPDATE SET request_count = request_count + 1",
                (subject_hash, window_bucket),
            )
            row = self._connection.execute(
                "SELECT request_count FROM api_rate_limits "
                "WHERE subject_hash = ? AND window_bucket = ?",
                (subject_hash, window_bucket),
            ).fetchone()
            # Keep only the current and immediately preceding windows.
            self._connection.execute(
                "DELETE FROM api_rate_limits WHERE window_bucket < ?",
                (window_bucket - 1,),
            )
            return int(row["request_count"])

    def create_workspace(self, *, workspace_id: str, name: str, created_at: str) -> bool:
        if (
            not isinstance(workspace_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", workspace_id)
            or not isinstance(name, str) or not name.strip()
            or not isinstance(created_at, str) or not created_at.strip()
        ):
            raise ValueError("workspace id must be a safe identifier and name/timestamp must be non-empty")
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO workspaces(workspace_id, name, created_at) VALUES (?, ?, ?)",
                (workspace_id, name, created_at),
            )
            if cursor.rowcount == 0:
                row = self._connection.execute(
                    "SELECT name FROM workspaces WHERE workspace_id = ?", (workspace_id,)
                ).fetchone()
                if row is None or row["name"] != name:
                    raise RegistryConflictError("workspace id already exists with different metadata")
                return False
        return True

    def create_workspace_with_credential(
        self, *, workspace_id: str, name: str, created_at: str,
        credential_id: str, key_hash: str, role: str = "admin",
        actor_workspace_id: str, actor_credential_id: str,
    ) -> None:
        if (
            not isinstance(workspace_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", workspace_id)
            or not isinstance(name, str) or not name.strip()
        ):
            raise ValueError("workspace id must be a safe identifier and name must be non-empty")
        if role not in {"admin", "operator", "analyst", "ingestor", "reader"}:
            raise ValueError("unsupported initial workspace role")
        if not re.fullmatch(r"[a-f0-9]{64}", key_hash):
            raise ValueError("credential key hash must be a SHA-256 hex digest")
        self._parse_timestamp(created_at)
        if not self.workspace_exists(actor_workspace_id):
            raise LookupError("audit actor workspace not found")
        try:
            with self._lock, self._connection:
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(
                    "INSERT INTO workspaces(workspace_id, name, created_at) VALUES (?, ?, ?)",
                    (workspace_id, name, created_at),
                )
                self._connection.execute(
                    "INSERT INTO api_credentials "
                    "(credential_id, key_hash, workspace_id, role, created_at, expires_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                    (credential_id, key_hash, workspace_id, role, created_at),
                )
                self._append_security_audit_event_locked(
                    workspace_id=actor_workspace_id, occurred_at=created_at,
                    actor_credential_id=actor_credential_id,
                    action="workspace.created", target_id=workspace_id,
                    details={"initial_admin_credential_id": credential_id},
                )
        except sqlite3.IntegrityError as exc:
            raise RegistryConflictError("workspace or initial credential already exists") from exc

    def _append_security_audit_event_locked(
        self, *, workspace_id: str, occurred_at: str, actor_credential_id: str,
        action: str, target_id: str, details: dict[str, Any],
    ) -> int:
        if not isinstance(details, dict):
            raise ValueError("security audit details must be an object")
        identity = (workspace_id, actor_credential_id, action, target_id, occurred_at)
        if any(not isinstance(value, str) or not value.strip() for value in identity):
            raise ValueError("security audit identity fields must be non-empty")
        details_json = self._json(details)
        previous = self._connection.execute(
            "SELECT entry_hash FROM security_audit_events "
            "WHERE workspace_id = ? ORDER BY audit_id DESC LIMIT 1",
            (workspace_id,),
        ).fetchone()
        previous_hash = previous["entry_hash"] if previous else "0" * 64
        canonical = self._json({
            "workspace_id": workspace_id, "occurred_at": occurred_at,
            "actor_credential_id": actor_credential_id, "action": action,
            "target_id": target_id, "details": json.loads(details_json),
            "previous_hash": previous_hash,
        })
        entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        cursor = self._connection.execute(
            "INSERT INTO security_audit_events "
            "(workspace_id, occurred_at, actor_credential_id, action, target_id, "
            "details_json, previous_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (workspace_id, occurred_at, actor_credential_id, action, target_id,
             details_json, previous_hash, entry_hash),
        )
        return int(cursor.lastrowid)

    def record_security_audit_event(
        self, *, workspace_id: str, occurred_at: str, actor_credential_id: str,
        action: str, target_id: str, details: dict[str, Any],
    ) -> int:
        self._parse_timestamp(occurred_at)
        if not isinstance(details, dict):
            raise ValueError("security audit details must be an object")
        values = (actor_credential_id, action, target_id)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("security audit identity fields must be non-empty")
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            return self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=occurred_at,
                actor_credential_id=actor_credential_id, action=action,
                target_id=target_id, details=details,
            )

    def create_api_credential_with_audit(
        self, *, credential_id: str, key_hash: str, workspace_id: str,
        role: str, created_at: str, actor_credential_id: str,
        expires_at: str | None = None,
    ) -> None:
        if role not in {"owner", "admin", "operator", "analyst", "ingestor", "reader"}:
            raise ValueError("unsupported credential role")
        if not re.fullmatch(r"[a-f0-9]{64}", key_hash):
            raise ValueError("credential key hash must be a SHA-256 hex digest")
        if expires_at is not None:
            self._parse_timestamp(expires_at)
        self._parse_timestamp(created_at)
        if not self.workspace_exists(workspace_id):
            raise LookupError("workspace not found")
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                self._connection.execute(
                    "INSERT INTO api_credentials "
                    "(credential_id, key_hash, workspace_id, role, created_at, expires_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    (credential_id, key_hash, workspace_id, role, created_at, expires_at),
                )
                self._append_security_audit_event_locked(
                    workspace_id=workspace_id, occurred_at=created_at,
                    actor_credential_id=actor_credential_id,
                    action="credential.created", target_id=credential_id,
                    details={"role": role, "expires_at": expires_at},
                )
            except sqlite3.IntegrityError as exc:
                raise RegistryConflictError("credential identity or workspace is invalid") from exc

    def revoke_api_credential_with_audit(
        self, *, credential_id: str, workspace_id: str, revoked_at: str,
        actor_credential_id: str, role: str,
    ) -> bool:
        self._parse_timestamp(revoked_at)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            cursor = self._connection.execute(
                "UPDATE api_credentials SET revoked_at = ? "
                "WHERE credential_id = ? AND workspace_id = ? AND revoked_at IS NULL",
                (revoked_at, credential_id, workspace_id),
            )
            if cursor.rowcount != 1:
                return False
            self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=revoked_at,
                actor_credential_id=actor_credential_id,
                action="credential.revoked", target_id=credential_id,
                details={"role": role},
            )
            return True

    def list_security_audit_events(
        self, *, workspace_id: str, limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._lock:
            rows = self._connection.execute(
                "SELECT audit_id, occurred_at, actor_credential_id, action, target_id, "
                "details_json, previous_hash, entry_hash FROM security_audit_events "
                "WHERE workspace_id = ? ORDER BY audit_id DESC LIMIT ?",
                (workspace_id, limit),
            ).fetchall()
        return [{
            "audit_id": row["audit_id"], "occurred_at": row["occurred_at"],
            "actor_credential_id": row["actor_credential_id"], "action": row["action"],
            "target_id": row["target_id"], "details": json.loads(row["details_json"]),
            "previous_hash": row["previous_hash"], "entry_hash": row["entry_hash"],
        } for row in rows]

    def verify_security_audit_chain(self, *, workspace_id: str) -> dict[str, Any]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT audit_id, workspace_id, occurred_at, actor_credential_id, action, "
                "target_id, details_json, previous_hash, entry_hash "
                "FROM security_audit_events WHERE workspace_id = ? ORDER BY audit_id",
                (workspace_id,),
            ).fetchall()
        previous_hash = "0" * 64
        for row in rows:
            canonical = self._json({
                "workspace_id": workspace_id, "occurred_at": row["occurred_at"],
                "actor_credential_id": row["actor_credential_id"], "action": row["action"],
                "target_id": row["target_id"], "details": json.loads(row["details_json"]),
                "previous_hash": previous_hash,
            })
            expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if row["previous_hash"] != previous_hash or row["entry_hash"] != expected:
                return {"valid": False, "event_count": len(rows), "broken_at": row["audit_id"]}
            previous_hash = row["entry_hash"]
        return {"valid": True, "event_count": len(rows), "broken_at": None}

    def workspace_exists(self, workspace_id: str) -> bool:
        with self._lock:
            return self._connection.execute(
                "SELECT 1 FROM workspaces WHERE workspace_id = ?", (workspace_id,)
            ).fetchone() is not None

    def model_in_workspace(self, *, model_id: str, workspace_id: str) -> bool:
        with self._lock:
            return self._connection.execute(
                "SELECT 1 FROM models WHERE model_id = ? AND workspace_id = ?",
                (model_id, workspace_id),
            ).fetchone() is not None

    def upsert_bootstrap_credential(
        self, *, key_hash: str, workspace_id: str, created_at: str,
    ) -> None:
        if not self.workspace_exists(workspace_id):
            raise LookupError("bootstrap workspace not found")
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO api_credentials "
                "(credential_id, key_hash, workspace_id, role, created_at, expires_at, revoked_at) "
                "VALUES ('bootstrap', ?, ?, 'owner', ?, NULL, NULL) "
                "ON CONFLICT(credential_id) DO UPDATE SET "
                "key_hash=excluded.key_hash, workspace_id=excluded.workspace_id, "
                "role='owner', created_at=excluded.created_at, expires_at=NULL, revoked_at=NULL",
                (key_hash, workspace_id, created_at),
            )

    def create_api_credential(
        self, *, credential_id: str, key_hash: str, workspace_id: str,
        role: str, created_at: str, expires_at: str | None = None,
    ) -> None:
        if role not in {"owner", "admin", "operator", "analyst", "ingestor", "reader"}:
            raise ValueError("unsupported credential role")
        if not re.fullmatch(r"[a-f0-9]{64}", key_hash):
            raise ValueError("credential key hash must be a SHA-256 hex digest")
        if expires_at is not None:
            self._parse_timestamp(expires_at)
        if not self.workspace_exists(workspace_id):
            raise LookupError("workspace not found")
        try:
            with self._lock, self._connection:
                self._connection.execute(
                    "INSERT INTO api_credentials "
                    "(credential_id, key_hash, workspace_id, role, created_at, expires_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, NULL)",
                    (credential_id, key_hash, workspace_id, role, created_at, expires_at),
                )
        except sqlite3.IntegrityError as exc:
            raise RegistryConflictError("credential identity already exists") from exc

    def authenticate_api_key(
        self, *, key_hash: str, now: str, credential_id: str | None = None,
    ) -> dict[str, Any] | None:
        if credential_id is not None:
            with self._lock:
                row = self._connection.execute(
                    "SELECT credential_id, key_hash, workspace_id, role, expires_at, revoked_at "
                    "FROM api_credentials WHERE credential_id = ?", (credential_id,)
                ).fetchone()
            if row is not None and not hmac.compare_digest(key_hash, row["key_hash"]):
                return None
            if row is None:
                # Preserve bootstrap compatibility even if its operator-chosen
                # secret happens to match the generated-key textual format.
                with self._lock:
                    row = self._connection.execute(
                        "SELECT credential_id, key_hash, workspace_id, role, expires_at, revoked_at "
                        "FROM api_credentials WHERE key_hash = ?", (key_hash,)
                    ).fetchone()
        else:
            # The bootstrap key may be an operator-supplied legacy secret without
            # an embedded public credential id. Generated keys use the branch above.
            with self._lock:
                row = self._connection.execute(
                    "SELECT credential_id, key_hash, workspace_id, role, expires_at, revoked_at "
                    "FROM api_credentials WHERE key_hash = ?", (key_hash,)
                ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        if row["expires_at"] is not None:
            expiry = self._parse_timestamp(row["expires_at"])
            current = self._parse_timestamp(now)
            if current >= expiry:
                return None
        return dict(row)

    def get_api_credential(self, *, credential_id: str, workspace_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT credential_id, role, created_at, expires_at, revoked_at "
                "FROM api_credentials WHERE credential_id = ? AND workspace_id = ?",
                (credential_id, workspace_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def revoke_api_credential(
        self, *, credential_id: str, workspace_id: str, revoked_at: str,
    ) -> bool:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "UPDATE api_credentials SET revoked_at = ? "
                "WHERE credential_id = ? AND workspace_id = ? AND revoked_at IS NULL",
                (revoked_at, credential_id, workspace_id),
            )
            return cursor.rowcount == 1

    def list_api_credentials(self, *, workspace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT credential_id, role, created_at, expires_at, revoked_at "
                "FROM api_credentials WHERE workspace_id = ? ORDER BY created_at, credential_id",
                (workspace_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_workspace_membership(
        self, *, issuer: str, subject: str, workspace_id: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT issuer, subject, workspace_id, role, created_at, updated_at "
                "FROM workspace_memberships WHERE issuer = ? AND subject = ? "
                "AND workspace_id = ? AND revoked_at IS NULL",
                (issuer, subject, workspace_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_workspace_memberships(self, *, workspace_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT issuer, subject, workspace_id, role, created_at, updated_at, revoked_at "
                "FROM workspace_memberships WHERE workspace_id = ? "
                "ORDER BY subject, issuer",
                (workspace_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_workspace_membership(
        self, *, issuer: str, subject: str, workspace_id: str, role: str,
        occurred_at: str, actor_credential_id: str,
    ) -> bool:
        if not isinstance(issuer, str) or not issuer.startswith("https://") or len(issuer) > 500:
            raise ValueError("membership issuer must be a valid HTTPS issuer")
        if not isinstance(subject, str) or not subject or len(subject) > 255:
            raise ValueError("membership subject must be non-empty and at most 255 characters")
        if role not in {"owner", "admin", "operator", "analyst", "ingestor", "reader"}:
            raise ValueError("unsupported membership role")
        self._parse_timestamp(occurred_at)
        if not isinstance(actor_credential_id, str) or not actor_credential_id.strip():
            raise ValueError("membership actor must be non-empty")
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self._connection.execute(
                "SELECT role, revoked_at FROM workspace_memberships "
                "WHERE issuer = ? AND subject = ? AND workspace_id = ?",
                (issuer, subject, workspace_id),
            ).fetchone()
            if existing is not None and existing["revoked_at"] is None and existing["role"] == role:
                return False
            if existing is not None and existing["revoked_at"] is None and existing["role"] == "owner" and role != "owner":
                owners = self._connection.execute(
                    "SELECT COUNT(*) FROM workspace_memberships "
                    "WHERE workspace_id = ? AND role = 'owner' AND revoked_at IS NULL",
                    (workspace_id,),
                ).fetchone()[0]
                if owners <= 1:
                    raise ValueError("cannot remove the last active workspace owner")
            self._connection.execute(
                "INSERT INTO workspace_memberships "
                "(issuer, subject, workspace_id, role, created_at, updated_at, revoked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL) "
                "ON CONFLICT(issuer, subject, workspace_id) DO UPDATE SET "
                "role = excluded.role, updated_at = excluded.updated_at, revoked_at = NULL",
                (issuer, subject, workspace_id, role, occurred_at, occurred_at),
            )
            self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=occurred_at,
                actor_credential_id=actor_credential_id,
                action="workspace.membership.granted" if existing is None or existing["revoked_at"] else "workspace.membership.changed",
                target_id=hashlib.sha256((issuer + "\\0" + subject).encode("utf-8")).hexdigest(),
                details={"role": role},
            )
            return True

    def revoke_workspace_membership(
        self, *, issuer: str, subject: str, workspace_id: str,
        occurred_at: str, actor_credential_id: str,
    ) -> bool:
        self._parse_timestamp(occurred_at)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self._connection.execute(
                "SELECT role, revoked_at FROM workspace_memberships "
                "WHERE issuer = ? AND subject = ? AND workspace_id = ?",
                (issuer, subject, workspace_id),
            ).fetchone()
            if existing is None or existing["revoked_at"] is not None:
                return False
            if existing["role"] == "owner":
                owners = self._connection.execute(
                    "SELECT COUNT(*) FROM workspace_memberships "
                    "WHERE workspace_id = ? AND role = 'owner' AND revoked_at IS NULL",
                    (workspace_id,),
                ).fetchone()[0]
                if owners <= 1:
                    raise ValueError("cannot revoke the last active workspace owner")
            self._connection.execute(
                "UPDATE workspace_memberships SET revoked_at = ?, updated_at = ? "
                "WHERE issuer = ? AND subject = ? AND workspace_id = ? AND revoked_at IS NULL",
                (occurred_at, occurred_at, issuer, subject, workspace_id),
            )
            self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=occurred_at,
                actor_credential_id=actor_credential_id,
                action="workspace.membership.revoked",
                target_id=hashlib.sha256((issuer + "\\0" + subject).encode("utf-8")).hexdigest(),
                details={"role": existing["role"]},
            )
            return True

    def register_model(
        self, *, model_id: str, display_name: str, created_at: str,
        metadata: dict[str, Any] | None = None, workspace_id: str = "default",
    ) -> bool:
        """Register a stable external model identity; exact replays are idempotent."""
        if any(not isinstance(v, str) or not v.strip() for v in (model_id, display_name, created_at)):
            raise ValueError("model_id, display_name and created_at must be non-empty strings")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata must be an object")
        metadata_json = self._json(metadata or {})
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(
                "SELECT display_name, metadata_json, workspace_id FROM models WHERE model_id = ?",
                (model_id,),
            ).fetchone()
            values = (display_name, metadata_json)
            if row is not None:
                if row["workspace_id"] == workspace_id and tuple(row[:2]) == values:
                    return False
                raise RegistryConflictError("model_id already exists or is not available in this workspace")
            if self._connection.execute(
                "SELECT 1 FROM workspaces WHERE workspace_id = ?", (workspace_id,)
            ).fetchone() is None:
                raise LookupError("workspace not found")
            self._connection.execute(
                "INSERT INTO models(model_id, display_name, created_at, metadata_json, workspace_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (model_id, display_name, created_at, metadata_json, workspace_id),
            )
        return True

    def register_evaluation_contract(
        self, *, workspace_id: str, model_id: str, contract_id: str,
        contract: dict[str, Any], created_at: str, created_by: str,
    ) -> dict[str, Any]:
        """Register immutable contract metadata within the owning workspace."""
        from modelguard.evaluation import (
            canonical_evaluation_contract_json, evaluation_contract_fingerprint,
        )

        for value, field in (
            (workspace_id, "workspace_id"), (model_id, "model_id"),
            (contract_id, "contract_id"), (created_at, "created_at"),
            (created_by, "created_by"),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise ValueError(f"{field} must be a non-empty string of at most 200 characters")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", contract_id):
            raise ValueError("contract_id must be a safe opaque identifier")
        self._parse_timestamp(created_at)
        canonical_json = canonical_evaluation_contract_json(contract)
        fingerprint = evaluation_contract_fingerprint(contract)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            owner = self._connection.execute(
                "SELECT workspace_id FROM models WHERE model_id = ?", (model_id,)
            ).fetchone()
            if owner is None or owner["workspace_id"] != workspace_id:
                raise LookupError("model not found in workspace")
            existing = self._connection.execute(
                "SELECT fingerprint, canonical_json FROM evaluation_contracts "
                "WHERE workspace_id = ? AND model_id = ? AND contract_id = ?",
                (workspace_id, model_id, contract_id),
            ).fetchone()
            if existing is not None:
                if existing["fingerprint"] == fingerprint and existing["canonical_json"] == canonical_json:
                    return {"inserted": False, "contract_id": contract_id, "fingerprint": fingerprint}
                raise RegistryConflictError("evaluation contract identity is immutable and already exists")
            try:
                self._connection.execute(
                    "INSERT INTO evaluation_contracts "
                    "(workspace_id, model_id, contract_id, fingerprint, canonical_json, created_at, created_by) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (workspace_id, model_id, contract_id, fingerprint, canonical_json, created_at, created_by),
                )
            except sqlite3.IntegrityError as exc:
                raise RegistryConflictError(
                    "an identical evaluation contract fingerprint is already registered under another identity"
                ) from exc
            self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=created_at,
                actor_credential_id=created_by, action="evaluation_contract.registered",
                target_id=f"{model_id}:{contract_id}",
                details={"fingerprint": fingerprint, "schema_version": 1},
            )
        return {"inserted": True, "contract_id": contract_id, "fingerprint": fingerprint}

    def get_evaluation_contract(
        self, *, workspace_id: str, model_id: str, contract_id: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT contract_id, fingerprint, canonical_json, created_at, created_by "
                "FROM evaluation_contracts WHERE workspace_id = ? AND model_id = ? AND contract_id = ?",
                (workspace_id, model_id, contract_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "contract_id": row["contract_id"], "fingerprint": row["fingerprint"],
            "contract": json.loads(row["canonical_json"]), "created_at": row["created_at"],
            "created_by": row["created_by"],
        }

    def get_evaluation_contract_by_fingerprint(
        self, *, workspace_id: str, model_id: str, fingerprint: str,
    ) -> dict[str, Any] | None:
        """Resolve immutable declared task semantics for an event fingerprint."""
        with self._lock:
            row = self._connection.execute(
                "SELECT contract_id, fingerprint, canonical_json, created_at, created_by "
                "FROM evaluation_contracts WHERE workspace_id = ? AND model_id = ? AND fingerprint = ?",
                (workspace_id, model_id, fingerprint),
            ).fetchone()
        if row is None:
            return None
        return {
            "contract_id": row["contract_id"],
            "fingerprint": row["fingerprint"],
            "contract": json.loads(row["canonical_json"]),
            "created_at": row["created_at"],
            "created_by": row["created_by"],
        }

    def record_evaluation_run(
        self, *, workspace_id: str, run_id: str, model_id: str, model_version: str,
        contract_fingerprint: str, performance_kind: str, metric_name: str,
        window_start: str, window_end: str, labels_as_of: str, sample_count: int,
        metrics: dict[str, Any], snapshot_fingerprint: str,
        created_at: str, created_by: str,
        cohort_fingerprint: str | None = None,
        attestation_key_id: str | None = None,
        attestation_fingerprint: str | None = None,
        evaluator_version: str | None = None,
        evaluator_image_digest: str | None = None,
        model_artifact_sha256: str | None = None,
    ) -> bool:
        """Persist an immutable evaluation result recomputed from stored prediction/label events."""
        identity = (workspace_id, run_id, model_id, model_version, performance_kind,
                    metric_name, created_by)
        if any(not isinstance(value, str) or not value.strip() or len(value) > 200
               for value in identity):
            raise ValueError("evaluation run identity fields must be non-empty bounded strings")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", run_id):
            raise ValueError("run_id must be a safe opaque identifier")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", contract_fingerprint):
            raise ValueError("invalid contract fingerprint")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", snapshot_fingerprint):
            raise ValueError("invalid snapshot fingerprint")
        if cohort_fingerprint is not None and not re.fullmatch(
            r"sha256:[0-9a-f]{64}", cohort_fingerprint,
        ):
            raise ValueError("invalid cohort fingerprint")
        if model_artifact_sha256 is not None and not re.fullmatch(
            r"sha256:[0-9a-f]{64}", model_artifact_sha256,
        ):
            raise ValueError("invalid model artifact SHA-256 digest")
        if (attestation_key_id is not None) and model_artifact_sha256 is None:
            raise ValueError("trusted evaluator attestation requires a registered model artifact")
        if (attestation_key_id is None) != (attestation_fingerprint is None):
            raise ValueError("attestation key and fingerprint must be supplied together")
        if attestation_key_id is not None and (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", attestation_key_id)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", attestation_fingerprint or "")
        ):
            raise ValueError("invalid evaluator attestation metadata")
        if attestation_key_id is None:
            if evaluator_version is not None or evaluator_image_digest is not None:
                raise ValueError("evaluator identity requires a verified attestation")
        elif (
            not isinstance(evaluator_version, str)
            or not evaluator_version.strip() or len(evaluator_version) > 128
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", evaluator_image_digest or "")
        ):
            raise ValueError("invalid evaluator runtime identity")
        if type(sample_count) is not int or sample_count < 1:
            raise ValueError("sample_count must be a positive integer")
        if performance_kind not in {"classification", "regression"}:
            raise ValueError("unsupported performance_kind")
        if metric_name != ("accuracy" if performance_kind == "classification" else "mae"):
            raise ValueError("metric_name does not match performance_kind")
        start_dt = self._parse_timestamp(window_start)
        end_dt = self._parse_timestamp(window_end)
        as_of_dt = self._parse_timestamp(labels_as_of)
        self._parse_timestamp(created_at)
        if start_dt >= end_dt or as_of_dt < end_dt:
            raise ValueError("invalid evaluation run window or label cutoff")
        metrics_json = self._json(metrics)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            owner = self._connection.execute(
                "SELECT workspace_id FROM models WHERE model_id = ?", (model_id,),
            ).fetchone()
            if owner is None or owner["workspace_id"] != workspace_id:
                raise LookupError("model not found in workspace")
            if not self.has_model_version(model_id=model_id, version=model_version):
                raise LookupError("model version not found")
            contract = self._connection.execute(
                "SELECT 1 FROM evaluation_contracts WHERE workspace_id = ? AND model_id = ? AND fingerprint = ?",
                (workspace_id, model_id, contract_fingerprint),
            ).fetchone()
            if contract is None:
                raise LookupError("registered evaluation contract not found")
            values = (
                model_id, model_version, contract_fingerprint, performance_kind,
                metric_name, window_start, window_end, labels_as_of, sample_count,
                metrics_json, snapshot_fingerprint, cohort_fingerprint,
                attestation_key_id, attestation_fingerprint,
                evaluator_version, evaluator_image_digest, model_artifact_sha256, created_by,
            )
            existing = self._connection.execute(
                "SELECT model_id, model_version, contract_fingerprint, performance_kind, "
                "metric_name, window_start, window_end, labels_as_of, sample_count, "
                "metrics_json, snapshot_fingerprint, cohort_fingerprint, "
                "attestation_key_id, attestation_fingerprint, "
                "evaluator_version, evaluator_image_digest, model_artifact_sha256, created_by "
                "FROM evaluation_runs WHERE workspace_id = ? AND run_id = ?",
                (workspace_id, run_id),
            ).fetchone()
            if existing is not None:
                if tuple(existing) == values:
                    return False
                raise RegistryConflictError("evaluation run identity is immutable and already exists")
            self._connection.execute(
                "INSERT INTO evaluation_runs "
                "(workspace_id, run_id, model_id, model_version, contract_fingerprint, "
                "performance_kind, metric_name, window_start, window_end, labels_as_of, "
                "sample_count, metrics_json, snapshot_fingerprint, cohort_fingerprint, "
                "attestation_key_id, attestation_fingerprint, evaluator_version, evaluator_image_digest, "
                "model_artifact_sha256, created_at, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    workspace_id, run_id, model_id, model_version, contract_fingerprint,
                    performance_kind, metric_name, window_start, window_end, labels_as_of,
                    sample_count, metrics_json, snapshot_fingerprint, cohort_fingerprint,
                    attestation_key_id, attestation_fingerprint, evaluator_version, evaluator_image_digest,
                    model_artifact_sha256, created_at, created_by,
                ),
            )
            self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=created_at,
                actor_credential_id=created_by, action="evaluation_run.recorded",
                target_id=f"{model_id}:{run_id}",
                details={
                    "model_version": model_version,
                    "contract_fingerprint": contract_fingerprint,
                    "performance_kind": performance_kind,
                    "metric_name": metric_name,
                    "sample_count": sample_count,
                    "snapshot_fingerprint": snapshot_fingerprint,
                    "cohort_fingerprint": cohort_fingerprint,
                    "attestation_key_id": attestation_key_id,
                    "attestation_fingerprint": attestation_fingerprint,
                    "model_artifact_sha256": model_artifact_sha256,
                    "evaluator_version": evaluator_version,
                    "evaluator_image_digest": evaluator_image_digest,
                },
            )
        return True

    def get_evaluation_run(
        self, *, workspace_id: str, run_id: str,
    ) -> dict[str, Any] | None:
        """Fetch one immutable evaluation run from its owning workspace."""
        with self._lock:
            row = self._connection.execute(
                "SELECT run_id, model_id, model_version, contract_fingerprint, "
                "performance_kind, metric_name, window_start, window_end, labels_as_of, "
                "sample_count, metrics_json, snapshot_fingerprint, cohort_fingerprint, "
                "attestation_key_id, attestation_fingerprint, "
                "evaluator_version, evaluator_image_digest, model_artifact_sha256, created_at, created_by "
                "FROM evaluation_runs WHERE workspace_id = ? AND run_id = ?",
                (workspace_id, run_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row["run_id"], "model_id": row["model_id"],
            "model_version": row["model_version"],
            "contract_fingerprint": row["contract_fingerprint"],
            "performance_kind": row["performance_kind"], "metric_name": row["metric_name"],
            "window_start": row["window_start"], "window_end": row["window_end"],
            "labels_as_of": row["labels_as_of"], "sample_count": row["sample_count"],
            "metrics": json.loads(row["metrics_json"]),
            "snapshot_fingerprint": row["snapshot_fingerprint"],
            "cohort_fingerprint": row["cohort_fingerprint"],
            "cohort_identity_provenance": (
                "caller_declared_member_fingerprints"
                if row["cohort_fingerprint"] is not None else "missing"
            ),
            "attestation_key_id": row["attestation_key_id"],
            "attestation_fingerprint": row["attestation_fingerprint"],
            "evaluator_version": row["evaluator_version"],
            "evaluator_image_digest": row["evaluator_image_digest"],
            "model_artifact_sha256": row["model_artifact_sha256"],
            "model_artifact_bound": row["model_artifact_sha256"] is not None,
            "execution_attestation_verified": row["attestation_fingerprint"] is not None,
            "cohort_identity_verified": (
                row["attestation_fingerprint"] is not None
                and row["cohort_fingerprint"] is not None
            ),
            "created_at": row["created_at"], "created_by": row["created_by"],
            "provenance": "server_recomputed_from_persisted_prediction_label_events",
            "contract_execution_verified": row["attestation_fingerprint"] is not None,
        }

    def register_model_version(
        self, *, model_id: str, version: str, created_at: str,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Register an immutable model version before accepting its predictions."""
        if any(not isinstance(v, str) or not v.strip() for v in (model_id, version, created_at)):
            raise ValueError("model_id, version and created_at must be non-empty strings")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata must be an object")
        metadata_json = self._json(metadata or {})
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if self._connection.execute(
                "SELECT 1 FROM models WHERE model_id = ?", (model_id,)
            ).fetchone() is None:
                raise LookupError("model is not registered")
            row = self._connection.execute(
                "SELECT metadata_json FROM model_versions "
                "WHERE model_id = ? AND version = ?", (model_id, version),
            ).fetchone()
            values = (metadata_json,)
            if row is not None:
                if tuple(row) == values:
                    return False
                raise RegistryConflictError("model version already exists with different metadata")
            self._connection.execute(
                "INSERT INTO model_versions VALUES (?, ?, ?, ?)",
                (model_id, version, created_at, metadata_json),
            )
        return True

    def register_feature_schema(
        self, *, model_id: str, model_version: str, schema_version: str,
        schema: dict[str, Any], created_at: str,
    ) -> bool:
        """Register an immutable feature contract for one model version."""
        from modelguard.schemas import validate_feature_schema
        validate_feature_schema(schema)
        if any(not isinstance(v, str) or not v.strip() for v in (
            model_id, model_version, schema_version, created_at
        )):
            raise ValueError("model, version, schema version and timestamp are required")
        schema_json = self._json(schema)
        schema_hash = hashlib.sha256(schema_json.encode("utf-8")).hexdigest()
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if not self.has_model_version(model_id=model_id, version=model_version):
                raise LookupError("model version is not registered")
            row = self._connection.execute(
                "SELECT schema_json FROM feature_schemas WHERE model_id=? AND model_version=? AND schema_version=?",
                (model_id, model_version, schema_version),
            ).fetchone()
            if row is not None:
                if row["schema_json"] == schema_json:
                    return False
                raise RegistryConflictError("feature schema version already exists with different content")
            self._connection.execute(
                "INSERT INTO feature_schemas VALUES (?, ?, ?, ?, ?, ?)",
                (model_id, model_version, schema_version, schema_json, schema_hash, created_at),
            )
        return True

    def get_feature_schema(
        self, *, model_id: str, model_version: str, schema_version: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT schema_json, schema_hash FROM feature_schemas "
                "WHERE model_id=? AND model_version=? AND schema_version=?",
                (model_id, model_version, schema_version),
            ).fetchone()
        if row is None:
            return None
        actual_hash = hashlib.sha256(row["schema_json"].encode("utf-8")).hexdigest()
        if not hmac.compare_digest(actual_hash, row["schema_hash"]):
            raise RuntimeError("stored feature schema integrity check failed")
        return {
            "schema": json.loads(row["schema_json"]),
            "schema_hash": row["schema_hash"],
        }

    def has_model_version(self, *, model_id: str, version: str) -> bool:
        """Return whether a model/version identity is registered."""
        with self._lock:
            return self._connection.execute(
                "SELECT 1 FROM model_versions WHERE model_id = ? AND version = ?",
                (model_id, version),
            ).fetchone() is not None

    def list_models(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """Return models visible to one workspace; None is reserved for internal use."""
        with self._lock:
            if workspace_id is None:
                models = self._connection.execute(
                    "SELECT model_id, display_name, created_at, metadata_json FROM models ORDER BY model_id"
                ).fetchall()
            else:
                models = self._connection.execute(
                    "SELECT model_id, display_name, created_at, metadata_json FROM models "
                    "WHERE workspace_id = ?", (workspace_id,)
                ).fetchall()
            result = []
            for model in models:
                versions = self._connection.execute(
                    "SELECT version, created_at, metadata_json FROM model_versions "
                    "WHERE model_id = ? ORDER BY created_at, version", (model["model_id"],)
                ).fetchall()
                result.append({
                    "model_id": model["model_id"],
                    "display_name": model["display_name"],
                    "created_at": model["created_at"],
                    "metadata": json.loads(model["metadata_json"]),
                    "versions": [{
                        "version": item["version"],
                        "created_at": item["created_at"],
                        "metadata": json.loads(item["metadata_json"]),
                    } for item in versions],
                })
        return result

    def record_prediction(
        self, *, event_id: str, model_id: str, model_version: str,
        prediction_id: str, occurred_at: str, prediction: Any,
        confidence: float | None = None,
        workspace_id: str = "default",
        evaluation_contract_id: str | None = None,
        cohort_member_fingerprint: str | None = None,
        features: dict[str, Any] | None = None,
        schema_version: str | None = None,
    ) -> bool:
        """Insert a registered model event; feature payloads require a registered immutable schema."""
        required = (event_id, model_id, model_version, prediction_id, occurred_at)
        if any(not isinstance(value, str) or not value.strip() for value in required):
            raise ValueError("event and model identifiers and timestamp must be non-empty strings")
        if confidence is not None and not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        if cohort_member_fingerprint is not None and (
            not isinstance(cohort_member_fingerprint, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", cohort_member_fingerprint)
        ):
            raise ValueError("cohort_member_fingerprint must be a lowercase sha256 digest")
        if (features is None) != (schema_version is None):
            raise ValueError("features and schema_version must be supplied together")
        if features is not None and not isinstance(features, dict):
            raise ValueError("features must be an object")
        features_json = None
        if schema_version is not None:
            if not isinstance(schema_version, str) or not schema_version.strip():
                raise ValueError("schema_version must be a non-empty string")
            registered = self.get_feature_schema(
                model_id=model_id, model_version=model_version,
                schema_version=schema_version,
            )
            if registered is None:
                raise LookupError("feature schema is not registered")
            from modelguard.schemas import validate_features
            validate_features(features, registered["schema"])
            features_json = self._json(features)

        payload = self._json(prediction)
        contract_fingerprint = None
        with self._lock:
            owner = self._connection.execute(
                "SELECT workspace_id FROM models WHERE model_id = ?", (model_id,)
            ).fetchone()
        if owner is None or owner["workspace_id"] != workspace_id:
            raise LookupError("model not found in workspace")
        if evaluation_contract_id is not None:
            contract = self.get_evaluation_contract(
                workspace_id=workspace_id, model_id=model_id,
                contract_id=evaluation_contract_id,
            )
            if contract is None:
                raise LookupError("evaluation contract not found in workspace")
            contract_fingerprint = contract["fingerprint"]
        values = (
            model_id, model_version, prediction_id, occurred_at, payload,
            confidence, contract_fingerprint, cohort_member_fingerprint,
            features_json, schema_version,
        )
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self._connection.execute(
                "SELECT * FROM prediction_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if existing is not None:
                old = tuple(existing[key] for key in (
                    "model_id", "model_version", "prediction_id", "occurred_at",
                    "prediction_json", "confidence", "contract_fingerprint",
                    "cohort_member_fingerprint", "features_json", "schema_version",
                ))
                if old == values:
                    return False
                raise EventConflictError("event_id already exists with different content")
            identity = self._connection.execute(
                "SELECT event_id FROM prediction_events WHERE model_id = ? AND prediction_id = ?",
                (model_id, prediction_id),
            ).fetchone()
            if identity is not None:
                raise EventConflictError("prediction_id already exists for this model")
            if self._connection.execute(
                "SELECT 1 FROM model_versions WHERE model_id = ? AND version = ?",
                (model_id, model_version),
            ).fetchone() is None:
                raise LookupError("model version is not registered")
            self._connection.execute(
                "INSERT INTO prediction_events "
                "(event_id, model_id, model_version, prediction_id, occurred_at, "
                "prediction_json, confidence, contract_fingerprint, cohort_member_fingerprint, "
                "features_json, schema_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, *values),
            )
        return True

    def attach_label(
        self, *, model_id: str, prediction_id: str, label: Any,
        observed_at: str, source: str = "ground-truth",
        idempotency_key: str | None = None,
    ) -> bool:
        """Append a delayed label; stable idempotency keys make uncertain retries order-safe."""
        if not isinstance(observed_at, str) or not observed_at.strip():
            raise ValueError("observed_at must be a non-empty string")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not idempotency_key.strip()
            or len(idempotency_key) > 200
        ):
            raise ValueError("idempotency_key must be a non-empty string of at most 200 characters")
        label_json = self._json(label)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            event = self._connection.execute(
                "SELECT event_id FROM prediction_events WHERE model_id = ? AND prediction_id = ?",
                (model_id, prediction_id),
            ).fetchone()
            if event is None:
                raise LookupError("no prediction found for model_id and prediction_id")
            event_id = event["event_id"]
            if idempotency_key is not None:
                replay = self._connection.execute(
                    "SELECT label_json, observed_at, source FROM label_revisions "
                    "WHERE event_id = ? AND idempotency_key = ?",
                    (event_id, idempotency_key),
                ).fetchone()
                if replay is not None:
                    if tuple(replay) == (label_json, observed_at, source):
                        return False
                    raise EventConflictError(
                        "label idempotency_key already exists with different content"
                    )
            else:
                latest = self._connection.execute(
                    "SELECT label_json, observed_at, source FROM label_revisions "
                    "WHERE event_id = ? ORDER BY revision_id DESC LIMIT 1",
                    (event_id,),
                ).fetchone()
                if latest is not None and tuple(latest) == (label_json, observed_at, source):
                    return False
            self._connection.execute(
                "INSERT INTO label_revisions("
                "event_id, label_json, observed_at, source, idempotency_key"
                ") VALUES (?, ?, ?, ?, ?)",
                (event_id, label_json, observed_at, source, idempotency_key),
            )
        return True

    def latest_label(self, *, model_id: str, prediction_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT l.label_json, l.observed_at, l.source, l.revision_id "
                "FROM label_revisions l JOIN prediction_events p ON p.event_id = l.event_id "
                "WHERE p.model_id = ? AND p.prediction_id = ? "
                "ORDER BY l.revision_id DESC LIMIT 1",
                (model_id, prediction_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "label": json.loads(row["label_json"]),
            "observed_at": row["observed_at"],
            "source": row["source"],
            "revision": row["revision_id"],
        }

    @staticmethod
    def _parse_timestamp(value: str):
        from datetime import datetime
        if not isinstance(value, str) or not value.strip():
            raise ValueError("timestamps must be non-empty ISO-8601 strings")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("timestamps must be valid ISO-8601 values") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("timestamps must include a timezone")
        return parsed

    def prediction_window(
        self, *, model_id: str, model_version: str,
        start: str, end: str, labels_as_of: str,
    ) -> list[dict[str, Any]]:
        """Return predictions in [start, end) with only labels known by labels_as_of.

        Timestamps are compared as timezone-aware instants, not lexicographically,
        so mixed UTC offsets cannot silently corrupt a monitoring window.
        """
        start_dt = self._parse_timestamp(start)
        end_dt = self._parse_timestamp(end)
        as_of_dt = self._parse_timestamp(labels_as_of)
        if start_dt >= end_dt:
            raise ValueError("start must be earlier than end")
        if as_of_dt < end_dt:
            raise ValueError("labels_as_of must be at or after the window end")
        with self._lock:
            rows = self._connection.execute(
                "SELECT event_id, prediction_id, occurred_at, prediction_json, confidence, "
                "contract_fingerprint, cohort_member_fingerprint "
                "FROM prediction_events WHERE model_id = ? AND model_version = ?",
                (model_id, model_version),
            ).fetchall()
            result = []
            for row in rows:
                occurred = self._parse_timestamp(row["occurred_at"])
                if not start_dt <= occurred < end_dt:
                    continue
                revisions = self._connection.execute(
                    "SELECT label_json, observed_at, source, revision_id FROM label_revisions "
                    "WHERE event_id = ? ORDER BY revision_id",
                    (row["event_id"],),
                ).fetchall()
                eligible = [
                    revision for revision in revisions
                    if self._parse_timestamp(revision["observed_at"]) <= as_of_dt
                ]
                latest = max(
                    eligible,
                    key=lambda revision: (
                        self._parse_timestamp(revision["observed_at"]),
                        revision["revision_id"],
                    ),
                    default=None,
                )
                result.append({
                    "event_id": row["event_id"],
                    "prediction_id": row["prediction_id"],
                    "occurred_at": row["occurred_at"],
                    "prediction": json.loads(row["prediction_json"]),
                    "confidence": row["confidence"],
                    "contract_fingerprint": row["contract_fingerprint"],
                    "cohort_member_fingerprint": row["cohort_member_fingerprint"],
                    "label": json.loads(latest["label_json"]) if latest else None,
                    "label_observed_at": latest["observed_at"] if latest else None,
                    "label_source": latest["source"] if latest else None,
                    "label_revision": latest["revision_id"] if latest else None,
                })
        return result

    def comparison_windows(
        self, *, model_id: str, model_version: str,
        baseline_start: str, baseline_end: str,
        current_start: str, current_end: str, labels_as_of: str,
    ) -> dict[str, list[dict[str, Any]]]:
        """Read two non-overlapping prediction windows at one label cutoff/snapshot."""
        with self._lock:
            self._connection.execute("BEGIN")
            try:
                if not self.has_model_version(model_id=model_id, version=model_version):
                    raise LookupError("model version is not registered")
                baseline = self.prediction_window(
                    model_id=model_id, model_version=model_version,
                    start=baseline_start, end=baseline_end, labels_as_of=labels_as_of,
                )
                current = self.prediction_window(
                    model_id=model_id, model_version=model_version,
                    start=current_start, end=current_end, labels_as_of=labels_as_of,
                )
                return {"baseline": baseline, "current": current}
            finally:
                if self._connection.in_transaction:
                    self._connection.rollback()

    def save_reference_profile(
        self, *, model_id: str, model_version: str, profile_id: str,
        created_at: str, features: dict[str, Any],
    ) -> bool:
        """Persist caller-supplied aggregate reference counts, never raw feature rows."""
        if any(not isinstance(value, str) or not value.strip()
               for value in (model_id, model_version, profile_id, created_at)):
            raise ValueError("profile identity and timestamp must be non-empty strings")
        if not isinstance(features, dict) or not features:
            raise ValueError("features must be a non-empty object")
        payload = self._json(features)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if not self.has_model_version(model_id=model_id, version=model_version):
                raise LookupError("model version is not registered")
            row = self._connection.execute(
                "SELECT features_json FROM reference_profiles "
                "WHERE model_id = ? AND model_version = ? AND profile_id = ?",
                (model_id, model_version, profile_id),
            ).fetchone()
            if row is not None:
                if row["features_json"] == payload:
                    return False
                raise RegistryConflictError("reference profile identity already exists with different content")
            self._connection.execute(
                "INSERT INTO reference_profiles VALUES (?, ?, ?, ?, ?)",
                (model_id, model_version, profile_id, created_at, payload),
            )
        return True

    def get_reference_profile(
        self, *, model_id: str, model_version: str, profile_id: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT created_at, features_json FROM reference_profiles "
                "WHERE model_id = ? AND model_version = ? AND profile_id = ?",
                (model_id, model_version, profile_id),
            ).fetchone()
        if row is None:
            return None
        return {"created_at": row["created_at"], "features": json.loads(row["features_json"])}

    def record_operational_event(
        self, *, event_id: str, model_id: str, model_version: str,
        component: str, status: str, occurred_at: str,
        latency_ms: float | None = None, error_code: str | None = None,
    ) -> bool:
        """Persist bounded operational metadata without raw exception messages."""
        if any(not isinstance(value, str) or not value.strip()
               for value in (event_id, model_id, model_version, component, occurred_at)):
            raise ValueError("event identity, component and timestamp must be non-empty strings")
        if status not in {"ok", "degraded", "failed"}:
            raise ValueError("status must be ok, degraded or failed")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", component):
            raise ValueError("component must be a short opaque identifier")
        if error_code is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", error_code):
            raise ValueError("error_code must be a short opaque code, not free text")
        self._parse_timestamp(occurred_at)
        if latency_ms is not None and (
            isinstance(latency_ms, bool) or not isinstance(latency_ms, (int, float))
            or not 0 <= latency_ms < float("inf")
        ):
            raise ValueError("latency_ms must be finite and non-negative")
        if error_code is not None and (not isinstance(error_code, str) or len(error_code) > 100):
            raise ValueError("error_code must be a string of at most 100 characters")
        values = (model_id, model_version, component, status, occurred_at, latency_ms, error_code)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self._connection.execute(
                "SELECT model_id, model_version, component, status, occurred_at, latency_ms, error_code "
                "FROM operational_events WHERE event_id = ?", (event_id,),
            ).fetchone()
            if existing is not None:
                if tuple(existing) == values:
                    return False
                raise EventConflictError("operational event_id already exists with different content")
            if not self.has_model_version(model_id=model_id, version=model_version):
                raise LookupError("model version is not registered")
            self._connection.execute(
                "INSERT INTO operational_events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, *values),
            )
        return True

    def operational_window(
        self, *, model_id: str, model_version: str, start: str, end: str,
    ) -> list[dict[str, Any]]:
        start_dt = self._parse_timestamp(start)
        end_dt = self._parse_timestamp(end)
        if start_dt >= end_dt:
            raise ValueError("start must be earlier than end")
        with self._lock:
            rows = self._connection.execute(
                "SELECT event_id, component, status, occurred_at, latency_ms, error_code "
                "FROM operational_events WHERE model_id = ? AND model_version = ?",
                (model_id, model_version),
            ).fetchall()
        result = []
        for row in rows:
            occurred = self._parse_timestamp(row["occurred_at"])
            if start_dt <= occurred < end_dt:
                result.append(dict(row))
        return result

    def record_investigation(
        self, *, investigation_id: str, model_id: str, model_version: str,
        created_at: str, window_start: str, window_end: str,
        status: str, rationale: str, evidence: dict[str, Any],
    ) -> bool:
        if status not in {"healthy", "warning", "degraded", "insufficient_evidence"}:
            raise ValueError("invalid investigation status")
        start_dt = self._parse_timestamp(window_start)
        end_dt = self._parse_timestamp(window_end)
        self._parse_timestamp(created_at)
        if start_dt >= end_dt:
            raise ValueError("investigation window_start must be earlier than window_end")
        if not isinstance(evidence, dict):
            raise ValueError("evidence must be an object")
        payload = self._json(evidence)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if not self.has_model_version(model_id=model_id, version=model_version):
                raise LookupError("model version is not registered")
            existing = self._connection.execute(
                "SELECT model_id, model_version, window_start, window_end, status, rationale, evidence_json "
                "FROM investigations WHERE investigation_id = ?", (investigation_id,),
            ).fetchone()
            values = (model_id, model_version, window_start, window_end, status, rationale, payload)
            if existing is not None:
                if tuple(existing) == values:
                    return False
                raise EventConflictError("investigation_id already exists with different content")
            self._connection.execute(
                "INSERT INTO investigations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (investigation_id, model_id, model_version, created_at,
                 window_start, window_end, status, rationale, payload),
            )
            if status in {"warning", "degraded"}:
                alert_id = "alert-" + hashlib.sha256(investigation_id.encode("utf-8")).hexdigest()[:32]
                self._connection.execute(
                    "INSERT INTO alert_events "
                    "(alert_id, investigation_id, model_id, model_version, created_at, "
                    "severity, status, rationale, evidence_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                    (alert_id, investigation_id, model_id, model_version, created_at,
                     status, rationale, payload),
                )
        return True

    def record_investigation_bundle(
        self, *, investigation_id: str, model_id: str, model_version: str,
        created_at: str, window_start: str, window_end: str,
        status: str, rationale: str, evidence: dict[str, Any],
        workspace_id: str, actor: str, audit_action: str,
        audit_details: dict[str, Any],
    ) -> tuple[bool, int]:
        """Atomically persist an investigation, its audit event and webhook outbox intent.

        The notification service uses a separate SQLite connection to this same
        database file. Writing the outbox rows through this event-store connection
        keeps all decision-side effects in one SQLite transaction.
        """
        if status not in {"healthy", "warning", "degraded", "insufficient_evidence"}:
            raise ValueError("invalid investigation status")
        start_dt = self._parse_timestamp(window_start)
        end_dt = self._parse_timestamp(window_end)
        self._parse_timestamp(created_at)
        if start_dt >= end_dt:
            raise ValueError("investigation window_start must be earlier than window_end")
        if not isinstance(evidence, dict) or not isinstance(audit_details, dict):
            raise ValueError("evidence and audit_details must be objects")
        strings = (workspace_id, actor, audit_action)
        if any(not isinstance(value, str) or not value.strip() for value in strings):
            raise ValueError("workspace and audit identity fields must be non-empty strings")
        payload = self._json(evidence)
        details_json = self._json(audit_details)
        queued = 0
        inserted = False
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                if not self.has_model_version(model_id=model_id, version=model_version):
                    raise LookupError("model version is not registered")
                existing = self._connection.execute(
                    "SELECT model_id, model_version, window_start, window_end, status, rationale, evidence_json "
                    "FROM investigations WHERE investigation_id = ?", (investigation_id,),
                ).fetchone()
                values = (model_id, model_version, window_start, window_end, status, rationale, payload)
                if existing is not None:
                    if tuple(existing) != values:
                        raise EventConflictError("investigation_id already exists with different content")
                else:
                    self._connection.execute(
                        "INSERT INTO investigations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (investigation_id, model_id, model_version, created_at,
                         window_start, window_end, status, rationale, payload),
                    )
                    inserted = True
                    if status in {"warning", "degraded"}:
                        alert_id = "alert-" + hashlib.sha256(investigation_id.encode("utf-8")).hexdigest()[:32]
                        self._connection.execute(
                            "INSERT INTO alert_events "
                            "(alert_id, investigation_id, model_id, model_version, created_at, "
                            "severity, status, rationale, evidence_json) "
                            "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                            (alert_id, investigation_id, model_id, model_version, created_at,
                             status, rationale, payload),
                        )

                # Repair a missing audit append on an idempotent replay, but never
                # append a second audit record for the same logical investigation.
                audit_exists = self._connection.execute(
                    "SELECT 1 FROM audit_events WHERE action=? AND entity_type='investigation' "
                    "AND entity_id=? AND model_id=? AND model_version=? LIMIT 1",
                    (audit_action, investigation_id, model_id, model_version),
                ).fetchone()
                if audit_exists is None:
                    previous = self._connection.execute(
                        "SELECT entry_hash FROM audit_events ORDER BY audit_id DESC LIMIT 1"
                    ).fetchone()
                    previous_hash = previous["entry_hash"] if previous else "0" * 64
                    canonical = self._json({
                        "occurred_at": created_at, "actor": actor, "action": audit_action,
                        "model_id": model_id, "model_version": model_version,
                        "entity_type": "investigation", "entity_id": investigation_id,
                        "details": json.loads(details_json), "previous_hash": previous_hash,
                    })
                    entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                    self._connection.execute(
                        "INSERT INTO audit_events "
                        "(occurred_at, actor, action, model_id, model_version, entity_type, entity_id, "
                        "details_json, previous_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (created_at, actor, audit_action, model_id, model_version,
                         "investigation", investigation_id, details_json, previous_hash, entry_hash),
                    )

                if status in {"warning", "degraded"}:
                    alert_id = "alert-" + hashlib.sha256(investigation_id.encode("utf-8")).hexdigest()[:32]
                    alert_row = self._connection.execute(
                        "SELECT alert_id, created_at, severity, status, rationale FROM alert_events "
                        "WHERE alert_id=? AND model_id=? AND model_version=?",
                        (alert_id, model_id, model_version),
                    ).fetchone()
                    # In-memory test stores may use a separate in-memory notification
                    # connection; file-backed deployments share this database schema.
                    outbox_table = self._connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='notification_outbox'"
                    ).fetchone()
                    if alert_row is not None and outbox_table is not None:
                        alert = {
                            "alert_id": alert_row["alert_id"], "model_id": model_id,
                            "model_version": model_version, "severity": alert_row["severity"],
                            "created_at": alert_row["created_at"], "rationale": alert_row["rationale"],
                            "status": alert_row["status"],
                        }
                        alert_json = json.dumps(alert, sort_keys=True, separators=(",", ":"), allow_nan=False)
                        destinations = self._connection.execute(
                            "SELECT destination_id, minimum_severity, max_attempts, backoff_seconds "
                            "FROM notification_destinations WHERE workspace_id=? AND enabled=1 "
                            "AND secret_ciphertext<>''",
                            (workspace_id,),
                        ).fetchall()
                        for destination in destinations:
                            if destination["minimum_severity"] == "degraded" and status != "degraded":
                                continue
                            delivery_id = str(uuid.uuid5(
                                uuid.NAMESPACE_URL,
                                f"modelguard:{workspace_id}:{destination['destination_id']}:{alert_id}",
                            ))
                            cursor = self._connection.execute(
                                "INSERT OR IGNORE INTO notification_outbox "
                                "(delivery_id,workspace_id,destination_id,alert_id,payload_json,status,"
                                "attempt_count,max_attempts,backoff_seconds,available_at,created_at,updated_at) "
                                "VALUES (?,?,?,?,?,'pending',0,?,?,?,?,?)",
                                (delivery_id, workspace_id, destination["destination_id"], alert_id,
                                 alert_json, destination["max_attempts"], destination["backoff_seconds"],
                                 time.time(), created_at, created_at),
                            )
                            queued += cursor.rowcount
                self._connection.commit()
            except BaseException:
                self._connection.rollback()
                raise
        return inserted, queued

    def get_investigation(
        self, *, investigation_id: str, model_id: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT investigation_id, created_at, window_start, window_end, status, "
                "rationale, evidence_json FROM investigations "
                "WHERE investigation_id=? AND model_id=?",
                (investigation_id, model_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "investigation_id": row["investigation_id"],
            "created_at": row["created_at"],
            "window": {"start": row["window_start"], "end": row["window_end"]},
            "status": row["status"], "rationale": row["rationale"],
            "evidence": json.loads(row["evidence_json"]),
        }

    def list_investigations(
        self, *, model_id: str, model_version: str,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT investigation_id, created_at, window_start, window_end, status, rationale, evidence_json "
                "FROM investigations WHERE model_id = ? AND model_version = ? ORDER BY created_at DESC",
                (model_id, model_version),
            ).fetchall()
        return [{
            "investigation_id": row["investigation_id"],
            "created_at": row["created_at"],
            "window": {"start": row["window_start"], "end": row["window_end"]},
            "status": row["status"], "rationale": row["rationale"],
            "evidence": json.loads(row["evidence_json"]),
        } for row in rows]

    def list_alerts(
        self, *, model_id: str, model_version: str, limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._lock:
            rows = self._connection.execute(
                "SELECT alert_id, investigation_id, created_at, severity, status, "
                "rationale, evidence_json, acknowledged_at, acknowledged_by "
                "FROM alert_events WHERE model_id = ? AND model_version = ? "
                "ORDER BY created_at DESC, alert_id DESC LIMIT ?",
                (model_id, model_version, limit),
            ).fetchall()
        return [{
            "alert_id": row["alert_id"],
            "investigation_id": row["investigation_id"],
            "created_at": row["created_at"],
            "severity": row["severity"],
            "status": row["status"],
            "rationale": row["rationale"],
            "evidence": json.loads(row["evidence_json"]),
            "acknowledged_at": row["acknowledged_at"],
            "acknowledged_by": row["acknowledged_by"],
        } for row in rows]

    def acknowledge_alert(
        self, *, alert_id: str, model_id: str, model_version: str,
        acknowledged_at: str, acknowledged_by: str,
    ) -> bool:
        if any(not isinstance(value, str) or not value.strip()
               for value in (alert_id, model_id, model_version, acknowledged_at, acknowledged_by)):
            raise ValueError("alert acknowledgement fields must be non-empty strings")
        self._parse_timestamp(acknowledged_at)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(
                "SELECT status, acknowledged_by FROM alert_events "
                "WHERE alert_id = ? AND model_id = ? AND model_version = ?",
                (alert_id, model_id, model_version),
            ).fetchone()
            if row is None:
                raise LookupError("alert not found")
            if row["status"] == "acknowledged":
                if row["acknowledged_by"] == acknowledged_by:
                    return False
                raise EventConflictError("alert was already acknowledged by another actor")
            self._connection.execute(
                "UPDATE alert_events SET status = 'acknowledged', acknowledged_at = ?, "
                "acknowledged_by = ? WHERE alert_id = ? AND status = 'open'",
                (acknowledged_at, acknowledged_by, alert_id),
            )
            # Commit the state transition and its audit evidence atomically.
            details_json = self._json({"acknowledgement": "human_operator"})
            previous = self._connection.execute(
                "SELECT entry_hash FROM audit_events ORDER BY audit_id DESC LIMIT 1"
            ).fetchone()
            previous_hash = previous["entry_hash"] if previous else "0" * 64
            canonical = self._json({
                "occurred_at": acknowledged_at, "actor": acknowledged_by,
                "action": "alert.acknowledged", "model_id": model_id,
                "model_version": model_version, "entity_type": "alert",
                "entity_id": alert_id, "details": json.loads(details_json),
                "previous_hash": previous_hash,
            })
            entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            self._connection.execute(
                "INSERT INTO audit_events "
                "(occurred_at, actor, action, model_id, model_version, entity_type, entity_id, "
                "details_json, previous_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (acknowledged_at, acknowledged_by, "alert.acknowledged", model_id,
                 model_version, "alert", alert_id, details_json, previous_hash, entry_hash),
            )
        return True

    def save_investigation_policy(
        self, *, model_id: str, model_version: str, policy_id: str,
        policy_version: str, created_at: str, policy: dict[str, Any],
    ) -> bool:
        """Store immutable, versioned investigation thresholds."""
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (model_id, model_version, policy_id, policy_version, created_at)
        ):
            raise ValueError("policy identity and timestamp must be non-empty strings")
        self._parse_timestamp(created_at)
        if not isinstance(policy, dict) or not policy:
            raise ValueError("policy must be a non-empty object")
        payload = self._json(policy)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if not self.has_model_version(model_id=model_id, version=model_version):
                raise LookupError("model version is not registered")
            existing = self._connection.execute(
                "SELECT policy_json FROM investigation_policies "
                "WHERE model_id = ? AND model_version = ? AND policy_id = ? AND policy_version = ?",
                (model_id, model_version, policy_id, policy_version),
            ).fetchone()
            if existing is not None:
                if existing["policy_json"] == payload:
                    return False
                raise RegistryConflictError("policy identity/version already exists with different content")
            self._connection.execute(
                "INSERT INTO investigation_policies VALUES (?, ?, ?, ?, ?, ?)",
                (model_id, model_version, policy_id, policy_version, created_at, payload),
            )
        return True

    def get_investigation_policy(
        self, *, model_id: str, model_version: str,
        policy_id: str, policy_version: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT created_at, policy_json FROM investigation_policies "
                "WHERE model_id = ? AND model_version = ? AND policy_id = ? AND policy_version = ?",
                (model_id, model_version, policy_id, policy_version),
            ).fetchone()
        if row is None:
            return None
        return {"created_at": row["created_at"], "policy": json.loads(row["policy_json"])}

    def investigation_inputs(
        self, *, model_id: str, model_version: str, policy_id: str,
        policy_version: str, profile_id: str, start: str, end: str,
        labels_as_of: str,
    ) -> dict[str, Any]:
        """Read policy, profile and both event windows from one SQLite snapshot."""
        with self._lock:
            self._connection.execute("BEGIN")
            try:
                if not self.has_model_version(model_id=model_id, version=model_version):
                    raise LookupError("model version is not registered")
                policy = self.get_investigation_policy(
                    model_id=model_id, model_version=model_version,
                    policy_id=policy_id, policy_version=policy_version,
                )
                if policy is None:
                    raise LookupError("investigation policy version not found")
                profile = self.get_reference_profile(
                    model_id=model_id, model_version=model_version, profile_id=profile_id,
                )
                if profile is None:
                    raise LookupError("reference profile not found")
                predictions = self.prediction_window(
                    model_id=model_id, model_version=model_version,
                    start=start, end=end, labels_as_of=labels_as_of,
                )
                operations = self.operational_window(
                    model_id=model_id, model_version=model_version, start=start, end=end,
                )
                return {
                    "policy": policy, "profile": profile,
                    "predictions": predictions, "operations": operations,
                }
            finally:
                if self._connection.in_transaction:
                    self._connection.rollback()

    def record_audit_event(
        self, *, occurred_at: str, actor: str, action: str,
        model_id: str, model_version: str, entity_type: str,
        entity_id: str, details: dict[str, Any],
    ) -> int:
        """Append a hash-linked audit event; updates and deletes are blocked by triggers."""
        self._parse_timestamp(occurred_at)
        strings = (actor, action, model_id, model_version, entity_type, entity_id)
        if any(not isinstance(value, str) or not value.strip() for value in strings):
            raise ValueError("audit identity fields must be non-empty strings")
        if not isinstance(details, dict):
            raise ValueError("audit details must be an object")
        details_json = self._json(details)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            previous = self._connection.execute(
                "SELECT entry_hash FROM audit_events ORDER BY audit_id DESC LIMIT 1"
            ).fetchone()
            previous_hash = previous["entry_hash"] if previous else "0" * 64
            canonical = self._json({
                "occurred_at": occurred_at, "actor": actor, "action": action,
                "model_id": model_id, "model_version": model_version,
                "entity_type": entity_type, "entity_id": entity_id,
                "details": json.loads(details_json), "previous_hash": previous_hash,
            })
            entry_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            cursor = self._connection.execute(
                "INSERT INTO audit_events "
                "(occurred_at, actor, action, model_id, model_version, entity_type, entity_id, "
                "details_json, previous_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (occurred_at, actor, action, model_id, model_version, entity_type,
                 entity_id, details_json, previous_hash, entry_hash),
            )
            return int(cursor.lastrowid)

    def list_audit_events(
        self, *, model_id: str, model_version: str, limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._lock:
            rows = self._connection.execute(
                "SELECT audit_id, occurred_at, actor, action, entity_type, entity_id, "
                "details_json, previous_hash, entry_hash FROM audit_events "
                "WHERE model_id = ? AND model_version = ? ORDER BY audit_id DESC LIMIT ?",
                (model_id, model_version, limit),
            ).fetchall()
        return [{
            "audit_id": row["audit_id"], "occurred_at": row["occurred_at"],
            "actor": row["actor"], "action": row["action"],
            "entity_type": row["entity_type"], "entity_id": row["entity_id"],
            "details": json.loads(row["details_json"]),
            "previous_hash": row["previous_hash"], "entry_hash": row["entry_hash"],
        } for row in rows]

    def verify_audit_chain(self) -> dict[str, Any]:
        """Verify the complete append-only audit hash chain."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT audit_id, occurred_at, actor, action, model_id, model_version, "
                "entity_type, entity_id, details_json, previous_hash, entry_hash "
                "FROM audit_events ORDER BY audit_id"
            ).fetchall()
        previous_hash = "0" * 64
        for row in rows:
            if row["previous_hash"] != previous_hash:
                return {"valid": False, "event_count": len(rows), "broken_at": row["audit_id"]}
            canonical = self._json({
                "occurred_at": row["occurred_at"], "actor": row["actor"],
                "action": row["action"], "model_id": row["model_id"],
                "model_version": row["model_version"], "entity_type": row["entity_type"],
                "entity_id": row["entity_id"], "details": json.loads(row["details_json"]),
                "previous_hash": previous_hash,
            })
            expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            if row["entry_hash"] != expected:
                return {"valid": False, "event_count": len(rows), "broken_at": row["audit_id"]}
            previous_hash = row["entry_hash"]
        return {"valid": True, "event_count": len(rows), "broken_at": None}

    def backup_to(self, destination: str | Path) -> Path:
        """Create an integrity-checked, transactionally consistent SQLite backup.

        The backup is written to a temporary file in the destination directory
        and atomically replaces the destination only after SQLite's backup API
        completes and PRAGMA integrity_check succeeds. This is a local backup
        primitive, not an off-host backup or restore orchestration service.
        """
        target_path = Path(destination).expanduser().resolve()
        if self._database_path != ":memory:" and target_path == Path(self._database_path).expanduser().resolve():
            raise ValueError("backup destination must differ from the live database")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        with self._lock:
            try:
                with tempfile.NamedTemporaryFile(
                    prefix=f".{target_path.name}.", suffix=".backup",
                    dir=target_path.parent, delete=False,
                ) as temporary:
                    temporary_path = Path(temporary.name)
                backup_connection = sqlite3.connect(str(temporary_path), timeout=5.0)
                try:
                    self._connection.backup(backup_connection)
                    result = backup_connection.execute("PRAGMA integrity_check").fetchone()
                    if result is None or result[0] != "ok":
                        raise sqlite3.DatabaseError("SQLite backup integrity check failed")
                finally:
                    backup_connection.close()
                os.replace(temporary_path, target_path)
                temporary_path = None
                return target_path
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)

    def health_check(self) -> None:
        """Raise a SQLite error when the event store cannot serve reads."""
        with self._lock:
            self._connection.execute("SELECT 1").fetchone()

    def close(self) -> None:
        with self._lock:
            self._connection.close()


    def create_retention_policy(
        self, *, workspace_id: str, data_class: str, policy_version: str,
        retention_days: int, enabled: bool, created_at: str, created_by: str,
    ) -> bool:
        if data_class not in {"prediction_events", "feature_payloads", "operational_events"}:
            raise ValueError("unsupported retention data class")
        if type(retention_days) is not int or retention_days < 1:
            raise ValueError("retention_days must be a positive integer")
        if type(enabled) is not bool:
            raise ValueError("enabled must be a boolean")
        self._parse_timestamp(created_at)
        if not policy_version.strip() or not created_by.strip():
            raise ValueError("policy version and creator are required")
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if not self.workspace_exists(workspace_id):
                raise LookupError("workspace not found")
            existing = self._connection.execute(
                "SELECT retention_days, enabled FROM retention_policies "
                "WHERE workspace_id=? AND data_class=? AND policy_version=?",
                (workspace_id, data_class, policy_version),
            ).fetchone()
            if existing:
                if tuple(existing) == (retention_days, int(enabled)):
                    return False
                raise RegistryConflictError("retention policy versions are immutable")
            self._connection.execute(
                "INSERT INTO retention_policies VALUES(?,?,?,?,?,?,?)",
                (workspace_id, data_class, policy_version, retention_days,
                 int(enabled), created_at, created_by),
            )
            self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=created_at,
                actor_credential_id=created_by, action="retention.policy_created",
                target_id=f"{data_class}:{policy_version}",
                details={"data_class": data_class, "policy_version": policy_version,
                         "retention_days": retention_days, "enabled": enabled},
            )
            return True

    def add_retention_hold(
        self, *, workspace_id: str, event_id: str, reason_code: str,
        created_at: str, created_by: str,
    ) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", reason_code):
            raise ValueError("reason_code must be an opaque code")
        self._parse_timestamp(created_at)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            event = self._connection.execute(
                "SELECT p.event_id FROM prediction_events p JOIN models m ON m.model_id=p.model_id "
                "WHERE p.event_id=? AND m.workspace_id=?",
                (event_id, workspace_id),
            ).fetchone()
            if event is None:
                raise LookupError("prediction event not found")
            existing = self._connection.execute(
                "SELECT released_at FROM retention_holds WHERE workspace_id=? AND event_id=?",
                (workspace_id, event_id),
            ).fetchone()
            if existing and existing["released_at"] is None:
                return False
            self._connection.execute(
                "INSERT INTO retention_holds(workspace_id,event_id,reason_code,created_at,created_by,released_at,released_by) "
                "VALUES(?,?,?,?,?,NULL,NULL) ON CONFLICT(workspace_id,event_id) DO UPDATE SET "
                "reason_code=excluded.reason_code,created_at=excluded.created_at,created_by=excluded.created_by,released_at=NULL,released_by=NULL",
                (workspace_id, event_id, reason_code, created_at, created_by),
            )
            self._append_security_audit_event_locked(
                workspace_id=workspace_id, occurred_at=created_at,
                actor_credential_id=created_by, action="retention.hold_created",
                target_id=event_id, details={"reason_code": reason_code},
            )
            return True

    def release_retention_hold(
        self, *, workspace_id: str, event_id: str, occurred_at: str, released_by: str,
    ) -> bool:
        self._parse_timestamp(occurred_at)
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            cursor = self._connection.execute(
                "UPDATE retention_holds SET released_at=?,released_by=? "
                "WHERE workspace_id=? AND event_id=? AND released_at IS NULL",
                (occurred_at, released_by, workspace_id, event_id),
            )
            if cursor.rowcount:
                self._append_security_audit_event_locked(
                    workspace_id=workspace_id, occurred_at=occurred_at,
                    actor_credential_id=released_by, action="retention.hold_released",
                    target_id=event_id, details={},
                )
            return cursor.rowcount == 1

    def apply_retention_policy(
        self, *, workspace_id: str, data_class: str, policy_version: str,
        now: str, actor_credential_id: str,
    ) -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone
        self._parse_timestamp(now)
        if data_class not in {"prediction_events", "feature_payloads", "operational_events"}:
            raise ValueError("unsupported retention data class")
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            policy = self._connection.execute(
                "SELECT retention_days,enabled FROM retention_policies "
                "WHERE workspace_id=? AND data_class=? AND policy_version=?",
                (workspace_id, data_class, policy_version),
            ).fetchone()
            if policy is None:
                raise LookupError("retention policy not found")
            if not policy["enabled"]:
                raise ValueError("retention policy is disabled")
            instant = datetime.fromisoformat(now.replace("Z", "+00:00"))
            cutoff = (instant - timedelta(days=policy["retention_days"])).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            if data_class == "prediction_events":
                rows = self._connection.execute(
                    "SELECT p.event_id FROM prediction_events p JOIN models m ON m.model_id=p.model_id "
                    "WHERE m.workspace_id=? AND p.occurred_at < ? "
                    "AND NOT EXISTS (SELECT 1 FROM retention_holds h WHERE h.workspace_id=? "
                    "AND h.event_id=p.event_id AND h.released_at IS NULL) ORDER BY p.event_id",
                    (workspace_id, cutoff, workspace_id),
                ).fetchall()
                identifiers = [row["event_id"] for row in rows]
                if identifiers:
                    marks = ",".join("?" for _ in identifiers)
                    self._connection.execute(
                        f"DELETE FROM label_revisions WHERE event_id IN ({marks})", identifiers,
                    )
                    self._connection.execute(
                        f"DELETE FROM prediction_events WHERE event_id IN ({marks})", identifiers,
                    )
            elif data_class == "feature_payloads":
                rows = self._connection.execute(
                    "SELECT p.event_id FROM prediction_events p JOIN models m ON m.model_id=p.model_id "
                    "WHERE m.workspace_id=? AND p.occurred_at < ? AND p.features_json IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM retention_holds h WHERE h.workspace_id=? "
                    "AND h.event_id=p.event_id AND h.released_at IS NULL) ORDER BY p.event_id",
                    (workspace_id, cutoff, workspace_id),
                ).fetchall()
                identifiers = [row["event_id"] for row in rows]
                if identifiers:
                    marks = ",".join("?" for _ in identifiers)
                    self._connection.execute(
                        f"UPDATE prediction_events SET features_json=NULL, schema_version=NULL "
                        f"WHERE event_id IN ({marks})",
                        identifiers,
                    )
            else:
                rows = self._connection.execute(
                    "SELECT o.event_id FROM operational_events o JOIN models m ON m.model_id=o.model_id "
                    "WHERE m.workspace_id=? AND o.occurred_at < ? ORDER BY o.event_id",
                    (workspace_id, cutoff),
                ).fetchall()
                identifiers = [row["event_id"] for row in rows]
                if identifiers:
                    marks = ",".join("?" for _ in identifiers)
                    self._connection.execute(
                        f"DELETE FROM operational_events WHERE event_id IN ({marks})", identifiers,
                    )
            digest = hashlib.sha256(self._json(sorted(identifiers)).encode()).hexdigest()
            batch_id = hashlib.sha256(
                f"{workspace_id}:{data_class}:{policy_version}:{cutoff}:{digest}".encode()
            ).hexdigest()
            existing = self._connection.execute(
                "SELECT deleted_count FROM retention_deletion_batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO retention_deletion_batches VALUES(?,?,?,?,?,?,?,?)",
                    (batch_id, workspace_id, data_class, policy_version, cutoff,
                     len(identifiers), digest, now),
                )
                self._append_security_audit_event_locked(
                    workspace_id=workspace_id, occurred_at=now,
                    actor_credential_id=actor_credential_id,
                    action="retention.deletion_executed", target_id=batch_id,
                    details={"data_class": data_class, "policy_version": policy_version,
                             "cutoff": cutoff, "deleted_count": len(identifiers),
                             "identifier_digest": digest},
                )
            return {"batch_id": batch_id, "deleted_count": len(identifiers),
                    "cutoff": cutoff, "data_class": data_class,
                    "policy_version": policy_version}
