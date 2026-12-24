from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
from pathlib import Path
from threading import RLock
from typing import Any

from modelguard.validation import MetricConstraint, validate_candidate as evaluate_candidate


class DeploymentError(RuntimeError):
    """A deployment or rollback safety check failed."""


class DeploymentController:
    """Local artifact store with explicit approval, atomic pointers and exact rollback.

    This is a single-host local-mode controller, not a distributed deployment
    orchestrator. Artifacts are immutable and verified by SHA-256 before use.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self.db = sqlite3.connect(
            str(self.root / "deployments.sqlite3"), timeout=5.0,
            check_same_thread=False,
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS artifacts (
                model_id TEXT NOT NULL, version TEXT NOT NULL,
                path TEXT NOT NULL, sha256 TEXT NOT NULL, config_json TEXT NOT NULL,
                PRIMARY KEY(model_id, version)
            );
            CREATE TABLE IF NOT EXISTS deployments (
                model_id TEXT PRIMARY KEY, current_version TEXT NOT NULL,
                rollback_version TEXT
            );
            CREATE TABLE IF NOT EXISTS deployment_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, model_id TEXT NOT NULL,
                action TEXT NOT NULL, from_version TEXT, to_version TEXT NOT NULL,
                actor TEXT NOT NULL, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deployment_canaries (
                deployment_id TEXT PRIMARY KEY, model_id TEXT NOT NULL,
                version TEXT NOT NULL, status TEXT NOT NULL, metrics_json TEXT NOT NULL,
                checked_by TEXT NOT NULL, checked_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deployment_approvals (
                approval_id TEXT PRIMARY KEY, model_id TEXT NOT NULL,
                version TEXT NOT NULL, approved_by TEXT NOT NULL, reason TEXT NOT NULL,
                canary_deployment_id TEXT NOT NULL, consumed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS candidate_validations (
                model_id TEXT NOT NULL, version TEXT NOT NULL,
                status TEXT NOT NULL, reasons_json TEXT NOT NULL,
                comparisons_json TEXT NOT NULL, validated_by TEXT NOT NULL,
                PRIMARY KEY(model_id, version)
            );
            CREATE TRIGGER IF NOT EXISTS deployment_audit_no_update
            BEFORE UPDATE ON deployment_audit
            BEGIN SELECT RAISE(ABORT, 'deployment audit is append-only'); END;
            CREATE TRIGGER IF NOT EXISTS deployment_audit_no_delete
            BEFORE DELETE ON deployment_audit
            BEGIN SELECT RAISE(ABORT, 'deployment audit is append-only'); END;
        """)

    @staticmethod
    def _valid(value: str, label: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
            raise ValueError(f"invalid {label}")
        return value

    @staticmethod
    def _digest(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    def register_artifact_bytes(
        self, model_id: str, version: str, content: bytes,
        *, config: dict[str, Any] | None = None,
        registered_by: str = "local_process",
    ) -> str:
        """Register bounded artifact bytes without accepting a caller filesystem path."""
        if not isinstance(content, bytes) or not content:
            raise ValueError("artifact content must be non-empty bytes")
        if len(content) > 16 * 1024 * 1024:
            raise ValueError("artifact exceeds the 16 MiB local API upload limit")
        incoming = self.root / ".incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(dir=incoming, prefix="artifact-", delete=False)
        temporary_path = Path(handle.name)
        try:
            with handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            return self.register_artifact(
                model_id, version, temporary_path, config=config,
                registered_by=registered_by,
            )
        finally:
            temporary_path.unlink(missing_ok=True)

    def record_candidate_validation_result(
        self, model_id: str, version: str, *, status: str,
        reasons: tuple[str, ...], comparisons: dict[str, Any], validated_by: str,
    ) -> None:
        """Persist a lifecycle-API validation result for the local deployment gate."""
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if status not in {"approved", "rejected", "inconclusive"}:
            raise ValueError("invalid candidate validation status")
        if not isinstance(validated_by, str) or not validated_by.strip():
            raise ValueError("validated_by is required")
        reasons_json = json.dumps(list(reasons), separators=(",", ":"))
        comparisons_json = json.dumps(
            comparisons, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                "SELECT status,reasons_json,comparisons_json,validated_by "
                "FROM candidate_validations WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            expected = (status, reasons_json, comparisons_json, validated_by)
            if existing is not None:
                if tuple(existing) != expected:
                    raise DeploymentError("candidate validation is immutable for this artifact version")
                return
            self.db.execute(
                "INSERT INTO candidate_validations VALUES(?,?,?,?,?,?)",
                (model_id, version, status, reasons_json, comparisons_json, validated_by),
            )
            self.db.execute(
                "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) "
                "VALUES(?,?,?,?,?,?)",
                (model_id, "validate", None, version, validated_by,
                 status + ":" + ",".join(reasons)),
            )

    def register_artifact(
        self, model_id: str, version: str, source: str | Path, *,
        config: dict[str, Any] | None = None, registered_by: str = "local_process",
    ) -> str:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if not isinstance(registered_by, str) or not registered_by.strip():
            raise ValueError("registered_by is required")
        source_path = Path(source).resolve(strict=True)
        if not source_path.is_file():
            raise ValueError("artifact source must be a regular file")
        config_json = json.dumps(config or {}, sort_keys=True, separators=(",", ":"), allow_nan=False)
        destination_dir = self.artifacts / model_id / version
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / "model.artifact"
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                "SELECT sha256,config_json FROM artifacts WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            digest = self._digest(source_path)
            if existing:
                if existing["sha256"] != digest or existing["config_json"] != config_json:
                    raise DeploymentError("artifact version is immutable and already has different content or config")
                return digest
            fd, temporary = tempfile.mkstemp(dir=destination_dir, prefix=".incoming-")
            os.close(fd)
            try:
                shutil.copyfile(source_path, temporary)
                copied = Path(temporary)
                if self._digest(copied) != digest:
                    raise DeploymentError("artifact checksum changed during copy")
                os.replace(copied, destination)
                self.db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)",
                                (model_id, version, str(destination), digest, config_json))
                self.db.execute(
                    "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) "
                    "VALUES(?,?,?,?,?,?)",
                    (model_id, "register_artifact", None, version, registered_by, digest),
                )
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return digest

    def record_canary(
        self, model_id: str, version: str, *, deployment_id: str,
        checked_by: str, requests: int, errors: int, p95_latency_ms: float,
        regression: float, minimum_requests: int, maximum_error_rate: float,
        maximum_p95_latency_ms: float, maximum_regression: float = 0.0,
    ) -> dict[str, Any]:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if not deployment_id.strip() or not checked_by.strip():
            raise ValueError("deployment_id and checked_by are required")
        if requests < 0 or errors < 0 or errors > requests or minimum_requests < 1:
            raise ValueError("invalid canary sample counts")
        if (not 0 <= maximum_error_rate <= 1 or not 0 <= maximum_regression <= 1
                or maximum_p95_latency_ms < 0 or not 0 <= regression <= 1
                or p95_latency_ms < 0):
            raise ValueError("invalid canary thresholds or metrics")
        if requests < minimum_requests:
            status, reasons = "inconclusive", ["insufficient_canary_traffic"]
        else:
            reasons = []
            if errors / requests > maximum_error_rate:
                reasons.append("canary_error_rate_exceeded")
            if p95_latency_ms > maximum_p95_latency_ms:
                reasons.append("canary_latency_exceeded")
            if regression > maximum_regression:
                reasons.append("canary_regression_exceeded")
            status = "failed" if reasons else "passed"
        metrics = {"requests": requests, "errors": errors,
                   "error_rate": None if not requests else errors / requests,
                   "p95_latency_ms": p95_latency_ms, "regression": regression,
                   "thresholds": {"minimum_requests": minimum_requests,
                                  "maximum_error_rate": maximum_error_rate,
                                  "maximum_p95_latency_ms": maximum_p95_latency_ms,
                                  "maximum_regression": maximum_regression},
                   "reasons": reasons}
        metrics_json = json.dumps(metrics, allow_nan=False, sort_keys=True)
        checked_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                "SELECT model_id,version,status,metrics_json,checked_by FROM deployment_canaries WHERE deployment_id=?",
                (deployment_id,),
            ).fetchone()
            expected = (model_id, version, status, metrics_json, checked_by)
            if existing is not None:
                if tuple(existing) != expected:
                    raise DeploymentError("canary evidence is immutable; use a new deployment_id")
            else:
                self.db.execute(
                    "INSERT INTO deployment_canaries VALUES(?,?,?,?,?,?,?)",
                    (deployment_id, model_id, version, status, metrics_json,
                     checked_by, checked_at),
                )
                self.db.execute(
                    "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) "
                    "VALUES(?,?,?,?,?,?)",
                    (model_id, "canary", None, version, checked_by, status + ":" + metrics_json),
                )
        return {"deployment_id": deployment_id, "status": status,
                "reasons": reasons, **metrics}

    def validate_candidate(
        self, model_id: str, version: str, *,
        incumbent_metrics: dict[str, float], candidate_metrics: dict[str, float],
        constraints: dict[str, MetricConstraint], baseline_sample_size: int,
        candidate_sample_size: int, minimum_sample_size: int, validated_by: str,
    ) -> dict[str, Any]:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if not validated_by.strip():
            raise ValueError("validated_by is required")
        with self._lock:
            artifact = self.db.execute(
                "SELECT sha256 FROM artifacts WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
        if artifact is None:
            raise DeploymentError("candidate artifact is not registered")
        result = evaluate_candidate(
            incumbent_metrics, candidate_metrics, constraints,
            candidate_sample_size=candidate_sample_size,
            minimum_sample_size=minimum_sample_size,
            baseline_sample_size=baseline_sample_size,
        )
        # The local controller has no immutable, server-attested evaluation-run
        # records. Caller-supplied aggregates cannot establish execution provenance.
        result = type(result)(
            "inconclusive",
            tuple(dict.fromkeys((*result.reasons, "evaluation_execution_provenance_unverified"))),
            result.comparisons,
        )
        reasons_json = json.dumps(result.reasons)
        comparisons_json = json.dumps(result.comparisons, sort_keys=True, allow_nan=False)
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                "SELECT status,reasons_json,comparisons_json,validated_by FROM candidate_validations "
                "WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            expected = (result.status, reasons_json, comparisons_json, validated_by)
            if existing is not None:
                if tuple(existing) != expected:
                    raise DeploymentError("candidate validation is immutable for this artifact version")
            else:
                self.db.execute(
                    "INSERT INTO candidate_validations VALUES(?,?,?,?,?,?)",
                    (model_id, version, result.status, reasons_json,
                     comparisons_json, validated_by),
                )
                self.db.execute(
                    "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)",
                    (model_id, "validate", None, version, validated_by,
                     result.status + ":" + ",".join(result.reasons)),
                )
        return {"status": result.status, "reasons": result.reasons,
                "comparisons": result.comparisons}

    def approve_candidate(
        self, model_id: str, version: str, *,
        canary_deployment_id: str, approved_by: str, reason: str,
    ) -> str:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if not approved_by.strip() or not reason.strip():
            raise ValueError("approver and reason are required")
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            artifact = self.db.execute(
                "SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            if artifact is None or self._digest(Path(artifact["path"])) != artifact["sha256"]:
                raise DeploymentError("candidate artifact is missing or fails checksum verification")
            validation = self.db.execute(
                "SELECT status FROM candidate_validations WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            if validation is None or validation["status"] != "approved":
                raise DeploymentError("candidate has no persisted passing validation")
            canary = self.db.execute(
                "SELECT status FROM deployment_canaries WHERE deployment_id=? AND model_id=? AND version=?",
                (canary_deployment_id, model_id, version),
            ).fetchone()
            if canary is None or canary["status"] != "passed":
                raise DeploymentError("candidate has no passing canary evidence")
            approval_id = uuid.uuid4().hex
            self.db.execute(
                "INSERT INTO deployment_approvals VALUES(?,?,?,?,?,?,NULL)",
                (approval_id, model_id, version, approved_by, reason, canary_deployment_id),
            )
            self.db.execute(
                "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)",
                (model_id, "approve", None, version, approved_by, reason),
            )
            return approval_id

    def promote(self, model_id: str, version: str, *, approval_id: str) -> dict[str, str | None]:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            approval = self.db.execute(
                "SELECT approved_by,reason FROM deployment_approvals "
                "WHERE approval_id=? AND model_id=? AND version=? AND consumed_at IS NULL",
                (approval_id, model_id, version),
            ).fetchone()
            if approval is None:
                raise DeploymentError("a valid, unused explicit deployment approval is required")
            artifact = self.db.execute(
                "SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            if artifact is None or self._digest(Path(artifact["path"])) != artifact["sha256"]:
                raise DeploymentError("candidate artifact checksum verification failed")
            current = self.db.execute(
                "SELECT current_version FROM deployments WHERE model_id=?", (model_id,),
            ).fetchone()
            previous = current["current_version"] if current else None
            if previous == version:
                raise DeploymentError("candidate is already deployed")
            self.db.execute(
                "INSERT INTO deployments(model_id,current_version,rollback_version) VALUES(?,?,?) "
                "ON CONFLICT(model_id) DO UPDATE SET current_version=excluded.current_version,rollback_version=excluded.rollback_version",
                (model_id, version, previous),
            )
            self.db.execute(
                "UPDATE deployment_approvals SET consumed_at=? WHERE approval_id=?",
                (__import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(), approval_id),
            )
            self.db.execute(
                "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)",
                (model_id, "promote", previous, version, approval["approved_by"], approval["reason"]),
            )
        return {"model_id": model_id, "current_version": version, "rollback_version": previous}

    def rollback(self, model_id: str, *, approved_by: str, reason: str = "operator rollback") -> dict[str, str | None]:
        model_id = self._valid(model_id, "model_id")
        if not approved_by.strip():
            raise ValueError("approved_by is required")
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT current_version,rollback_version FROM deployments WHERE model_id=?", (model_id,)).fetchone()
            if row is None or row["rollback_version"] is None:
                raise DeploymentError("no previous deployment is available")
            target, current = row["rollback_version"], row["current_version"]
            artifact = self.db.execute("SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?", (model_id,target)).fetchone()
            if artifact is None or self._digest(Path(artifact["path"])) != artifact["sha256"]:
                raise DeploymentError("rollback artifact is missing or fails checksum verification")
            self.db.execute("UPDATE deployments SET current_version=?,rollback_version=? WHERE model_id=?", (target,current,model_id))
            self.db.execute("INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)", (model_id,"rollback",current,target,approved_by,reason))
        return {"model_id": model_id, "current_version": target, "rollback_version": current}

    def list_audit(self, model_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        model_id = self._valid(model_id, "model_id")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("audit limit must be between 1 and 500")
        with self._lock:
            rows = self.db.execute(
                "SELECT id,model_id,action,from_version,to_version,actor,reason "
                "FROM deployment_audit WHERE model_id=? ORDER BY id DESC LIMIT ?",
                (model_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def current(self, model_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.db.execute("SELECT d.current_version,a.path,a.sha256,a.config_json FROM deployments d JOIN artifacts a ON a.model_id=d.model_id AND a.version=d.current_version WHERE d.model_id=?", (model_id,)).fetchone()
        if row is None:
            return None
        path = Path(row["path"])
        if self._digest(path) != row["sha256"]:
            raise DeploymentError("deployed artifact checksum verification failed")
        return {"model_id": model_id, "version": row["current_version"], "artifact_path": str(path), "sha256": row["sha256"], "config": json.loads(row["config_json"])}

    def close(self) -> None:
        with self._lock:
            self.db.close()
