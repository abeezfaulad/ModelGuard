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
from functools import wraps
from typing import Any, Sequence

from modelguard.validation import MetricConstraint, validate_candidate as evaluate_candidate


class DeploymentError(RuntimeError):
    """A deployment or rollback safety check failed."""


def _serialized(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class DeploymentController:
    """Local artifact store with explicit approval, atomic pointers and exact rollback.

    This is a single-host local-mode controller, not a distributed deployment
    orchestrator. Artifacts are immutable and verified by SHA-256 before use.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.artifacts, 0o700)
        self._lock = RLock()
        database_path = self.root / "deployments.sqlite3"
        self.db = sqlite3.connect(
            str(database_path), timeout=5.0,
            check_same_thread=False,
        )
        os.chmod(database_path, 0o600)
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
                evidence_refs_json TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY(model_id, version)
            );
        """)
        validation_columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(candidate_validations)")
        }
        if "evidence_refs_json" not in validation_columns:
            self.db.execute(
                "ALTER TABLE candidate_validations ADD COLUMN evidence_refs_json TEXT NOT NULL DEFAULT '[]'"
            )

        # Migrate legacy absolute artifact paths to root-relative paths while the
        # controller is still opened at its original root. This makes later backup
        # restoration to a different root portable without trusting arbitrary paths.
        with self.db:
            for row in self.db.execute("SELECT model_id,version,path FROM artifacts").fetchall():
                stored_path = Path(row["path"])
                if not stored_path.is_absolute():
                    continue
                try:
                    relative_path = stored_path.resolve().relative_to(self.root)
                except (OSError, ValueError):
                    continue
                if relative_path.parts and relative_path.parts[0] == "artifacts":
                    self.db.execute(
                        "UPDATE artifacts SET path=? WHERE model_id=? AND version=?",
                        (relative_path.as_posix(), row["model_id"], row["version"]),
                    )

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

    def _artifact_path(self, stored_path: str) -> Path:
        candidate = Path(stored_path)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise DeploymentError("artifact path escapes the deployment root") from exc
        return resolved

    @_serialized
    def register_artifact(self, model_id: str, version: str, source: str | Path,
                          *, config: dict[str, Any] | None = None) -> str:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        source_path = Path(source).resolve(strict=True)
        if not source_path.is_file():
            raise ValueError("artifact source must be a regular file")
        config_json = json.dumps(config or {}, sort_keys=True, separators=(",", ":"), allow_nan=False)
        model_dir = self.artifacts / model_id
        model_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(model_dir, 0o700)
        destination_dir = model_dir / version
        destination_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(destination_dir, 0o700)
        destination = destination_dir / "model.artifact"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute("SELECT sha256 FROM artifacts WHERE model_id=? AND version=?", (model_id, version)).fetchone()
            digest = self._digest(source_path)
            if existing:
                if existing["sha256"] != digest:
                    raise DeploymentError("artifact version is immutable and already has different content")
                return digest
            fd, temporary = tempfile.mkstemp(dir=destination_dir, prefix=".incoming-")
            os.close(fd)
            try:
                shutil.copyfile(source_path, temporary)
                copied = Path(temporary)
                if self._digest(copied) != digest:
                    raise DeploymentError("artifact checksum changed during copy")
                os.replace(copied, destination)
                os.chmod(destination, 0o600)
                self.db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)",
                                (model_id, version, destination.relative_to(self.root).as_posix(), digest, config_json))
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return digest

    @_serialized
    def record_canary(
        self, model_id: str, version: str, *, deployment_id: str,
        checked_by: str, requests: int, errors: int, p95_latency_ms: float,
        regression: float, minimum_requests: int, maximum_error_rate: float,
        maximum_p95_latency_ms: float, maximum_regression: float = 0.0,
        attestation_fingerprint: str | None = None,
        window_start: str | None = None, window_end: str | None = None,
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
        if attestation_fingerprint is not None and not re.fullmatch(
            r"sha256:[0-9a-f]{64}", attestation_fingerprint,
        ):
            raise ValueError("invalid canary attestation fingerprint")
        if (window_start is None) != (window_end is None):
            raise ValueError("canary telemetry window boundaries must be supplied together")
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
                   "reasons": reasons,
                   "telemetry_attestation_fingerprint": attestation_fingerprint,
                   "window_start": window_start, "window_end": window_end}
        metrics_json = json.dumps(metrics, allow_nan=False, sort_keys=True)
        checked_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
        with self.db:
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
                    (model_id, "canary", None, version, checked_by,
                     status + ":" + ",".join(reasons)),
                )
        return {"deployment_id": deployment_id, "status": status,
                "reasons": reasons, **metrics}

    @_serialized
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
        with self.db:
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
                    "INSERT INTO candidate_validations "
                    "(model_id,version,status,reasons_json,comparisons_json,validated_by,evidence_refs_json) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (model_id, version, result.status, reasons_json,
                     comparisons_json, validated_by, "[]"),
                )
                self.db.execute(
                    "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)",
                    (model_id, "validate", None, version, validated_by,
                     result.status + ":" + ",".join(result.reasons)),
                )
        return {"status": result.status, "reasons": result.reasons,
                "comparisons": result.comparisons}

    @_serialized
    def record_verified_candidate_validation(
        self, model_id: str, version: str, *, status: str,
        reasons: tuple[str, ...], comparisons: dict[str, Any],
        evidence_refs: tuple[str, ...], validated_by: str,
    ) -> None:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if status != "approved":
            raise DeploymentError("only an approved trusted evaluation may be registered for deployment")
        if (
            not isinstance(evidence_refs, tuple) or len(evidence_refs) != 2
            or any(not isinstance(value, str) or not value.strip() for value in evidence_refs)
            or len(set(evidence_refs)) != 2
        ):
            raise DeploymentError("two distinct immutable evaluation run IDs are required")
        if not isinstance(validated_by, str) or not validated_by.strip():
            raise ValueError("validated_by is required")
        artifact = self.db.execute(
            "SELECT sha256 FROM artifacts WHERE model_id=? AND version=?",
            (model_id, version),
        ).fetchone()
        if artifact is None:
            raise DeploymentError("candidate artifact is not registered")
        reasons_json = json.dumps(reasons, separators=(",", ":"))
        comparisons_json = json.dumps(comparisons, sort_keys=True, separators=(",", ":"), allow_nan=False)
        refs_json = json.dumps(evidence_refs, separators=(",", ":"))
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                "SELECT status,reasons_json,comparisons_json,validated_by,evidence_refs_json "
                "FROM candidate_validations WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            expected = (status, reasons_json, comparisons_json, validated_by, refs_json)
            if existing is not None:
                if tuple(existing) != expected:
                    raise DeploymentError("candidate validation is immutable for this artifact version")
                return
            self.db.execute(
                "INSERT INTO candidate_validations "
                "(model_id,version,status,reasons_json,comparisons_json,validated_by,evidence_refs_json) "
                "VALUES(?,?,?,?,?,?,?)",
                (model_id, version, status, reasons_json, comparisons_json, validated_by, refs_json),
            )
            self.db.execute(
                "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) "
                "VALUES(?,?,?,?,?,?)",
                (model_id, "validate", None, version, validated_by,
                 "approved trusted evaluation runs:" + ",".join(evidence_refs)),
            )

    @_serialized
    def approve_candidate(
        self, model_id: str, version: str, *,
        canary_deployment_id: str, approved_by: str, reason: str,
    ) -> str:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if not approved_by.strip() or not reason.strip():
            raise ValueError("approver and reason are required")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            artifact = self.db.execute(
                "SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            if artifact is None or self._digest(self._artifact_path(artifact["path"])) != artifact["sha256"]:
                raise DeploymentError("candidate artifact is missing or fails checksum verification")
            validation = self.db.execute(
                "SELECT status,evidence_refs_json FROM candidate_validations WHERE model_id=? AND version=?",
                (model_id, version),
            ).fetchone()
            if (
                validation is None or validation["status"] != "approved"
                or len(json.loads(validation["evidence_refs_json"])) != 2
            ):
                raise DeploymentError("candidate has no persisted trusted evaluation-run validation")
            canary = self.db.execute(
                "SELECT status,metrics_json FROM deployment_canaries WHERE deployment_id=? AND model_id=? AND version=?",
                (canary_deployment_id, model_id, version),
            ).fetchone()
            if (
                canary is None or canary["status"] != "passed"
                or not json.loads(canary["metrics_json"]).get("telemetry_attestation_fingerprint")
            ):
                raise DeploymentError("candidate has no passing signed canary telemetry evidence")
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

    @_serialized
    def promote(self, model_id: str, version: str, *, approval_id: str) -> dict[str, str | None]:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        with self.db:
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
            if artifact is None or self._digest(self._artifact_path(artifact["path"])) != artifact["sha256"]:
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

    @_serialized
    def rollback(self, model_id: str, *, approved_by: str, reason: str = "operator rollback") -> dict[str, str | None]:
        model_id = self._valid(model_id, "model_id")
        if not approved_by.strip():
            raise ValueError("approved_by is required")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT current_version,rollback_version FROM deployments WHERE model_id=?", (model_id,)).fetchone()
            if row is None or row["rollback_version"] is None:
                raise DeploymentError("no previous deployment is available")
            target, current = row["rollback_version"], row["current_version"]
            artifact = self.db.execute("SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?", (model_id,target)).fetchone()
            if artifact is None or self._digest(self._artifact_path(artifact["path"])) != artifact["sha256"]:
                raise DeploymentError("rollback artifact is missing or fails checksum verification")
            self.db.execute("UPDATE deployments SET current_version=?,rollback_version=? WHERE model_id=?", (target,current,model_id))
            self.db.execute("INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)", (model_id,"rollback",current,target,approved_by,reason))
        return {"model_id": model_id, "current_version": target, "rollback_version": current}

    @_serialized
    def artifact_digest(self, model_id: str, version: str) -> str | None:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        row = self.db.execute(
            "SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?",
            (model_id, version),
        ).fetchone()
        if row is None:
            return None
        path = self._artifact_path(row["path"])
        if not path.is_file() or self._digest(path) != row["sha256"]:
            raise DeploymentError("artifact is missing or fails checksum verification")
        return row["sha256"]

    @_serialized
    def has_artifact(self, model_id: str, version: str) -> bool:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        row = self.db.execute(
            "SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?",
            (model_id, version),
        ).fetchone()
        return bool(
            row is not None and self._artifact_path(row["path"]).is_file()
            and self._digest(self._artifact_path(row["path"])) == row["sha256"]
        )

    @_serialized
    def list_audit(self, model_id: str, limit: int = 100) -> list[dict[str, Any]]:
        model_id = self._valid(model_id, "model_id")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        rows = self.db.execute(
            "SELECT action,from_version,to_version,actor,reason "
            "FROM deployment_audit WHERE model_id=? ORDER BY id DESC LIMIT ?",
            (model_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    @_serialized
    def current(self, model_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT d.current_version,a.path,a.sha256,a.config_json FROM deployments d JOIN artifacts a ON a.model_id=d.model_id AND a.version=d.current_version WHERE d.model_id=?", (model_id,)).fetchone()
        if row is None:
            return None
        path = self._artifact_path(row["path"])
        if self._digest(path) != row["sha256"]:
            raise DeploymentError("deployed artifact checksum verification failed")
        return {"model_id": model_id, "version": row["current_version"], "artifact_path": str(path), "sha256": row["sha256"], "config": json.loads(row["config_json"])}

    @_serialized
    def close(self) -> None:
        self.db.close()




def migrate_legacy_workspace_model(
    legacy_root: str | Path,
    target_root: str | Path,
    model_keys: str | Sequence[str],
) -> dict[str, Any]:
    """Copy one workspace's model namespaces out of a legacy shared controller.

    Pass one or more deployment model keys belonging to the same workspace.
    The legacy database is opened read-only and the original root is untouched.
    The new workspace root is published only after every referenced artifact,
    pointer and copied record has been verified.
    """
    keys = (model_keys,) if isinstance(model_keys, str) else tuple(model_keys)
    if not keys:
        raise ValueError("at least one model key is required")
    keys = tuple(DeploymentController._valid(key, "model_key") for key in keys)
    if len(set(keys)) != len(keys):
        raise ValueError("model keys must be unique")
    workspace_prefixes = {key.split("-", 1)[0] for key in keys}
    if len(workspace_prefixes) != 1:
        raise ValueError("all model keys must belong to the same workspace")

    source_root = Path(legacy_root).expanduser().resolve(strict=True)
    source_database = source_root / "deployments.sqlite3"
    if source_database.is_symlink() or not source_database.is_file():
        raise FileNotFoundError(source_database)
    source = sqlite3.connect(source_database.as_uri() + "?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    integrity = source.execute("PRAGMA integrity_check").fetchone()
    if integrity is None or integrity[0] != "ok":
        source.close()
        raise DeploymentError("legacy shared deployment database failed integrity_check")
    target = Path(target_root).expanduser().resolve()
    if target.exists():
        source.close()
        raise FileExistsError(target)
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{target.name}.migration-", dir=parent))
    destination = DeploymentController(stage)
    copied_artifacts = 0
    copied_records = 0
    verification_rows: dict[str, list[sqlite3.Row]] = {}
    try:
        for model_key in keys:
            source_artifacts = source.execute(
                "SELECT model_id,version,path,sha256,config_json FROM artifacts WHERE model_id=? ORDER BY version",
                (model_key,),
            ).fetchall()
            source_deployment = source.execute(
                "SELECT model_id,current_version,rollback_version FROM deployments WHERE model_id=?",
                (model_key,),
            ).fetchone()
            source_canaries = source.execute(
                "SELECT deployment_id,model_id,version,status,metrics_json,checked_by,checked_at "
                "FROM deployment_canaries WHERE model_id=?",
                (model_key,),
            ).fetchall()
            source_approvals = source.execute(
                "SELECT approval_id,model_id,version,approved_by,reason,canary_deployment_id,consumed_at "
                "FROM deployment_approvals WHERE model_id=?",
                (model_key,),
            ).fetchall()
            source_validations = source.execute(
                "SELECT * FROM candidate_validations WHERE model_id=?",
                (model_key,),
            ).fetchall()
            source_audit = source.execute(
                "SELECT model_id,action,from_version,to_version,actor,reason "
                "FROM deployment_audit WHERE model_id=? ORDER BY id",
                (model_key,),
            ).fetchall()
            for artifact in source_artifacts:
                stored_path = Path(artifact["path"])
                candidate = stored_path if stored_path.is_absolute() else source_root / stored_path
                source_path = candidate.resolve()
                try:
                    source_path.relative_to(source_root)
                except ValueError as exc:
                    raise DeploymentError("legacy artifact path escapes the shared controller root") from exc
                if (
                    not source_path.is_file()
                    or DeploymentController._digest(source_path) != artifact["sha256"]
                ):
                    raise DeploymentError(
                        f"legacy artifact is missing or corrupt: {model_key}@{artifact['version']}"
                    )
                digest = destination.register_artifact(
                    model_key, artifact["version"], source_path,
                    config=json.loads(artifact["config_json"]),
                )
                if digest != artifact["sha256"]:
                    raise DeploymentError("artifact digest changed during workspace migration")
                copied_artifacts += 1

            with destination.db:
                if source_deployment is not None:
                    destination.db.execute(
                        "INSERT INTO deployments(model_id,current_version,rollback_version) VALUES(?,?,?)",
                        (model_key, source_deployment["current_version"], source_deployment["rollback_version"]),
                    )
                for row in source_canaries:
                    destination.db.execute(
                        "INSERT INTO deployment_canaries VALUES(?,?,?,?,?,?,?)",
                        tuple(row[key] for key in (
                            "deployment_id", "model_id", "version", "status",
                            "metrics_json", "checked_by", "checked_at",
                        )),
                    )
                for row in source_approvals:
                    destination.db.execute(
                        "INSERT INTO deployment_approvals VALUES(?,?,?,?,?,?,?)",
                        tuple(row[key] for key in (
                            "approval_id", "model_id", "version", "approved_by",
                            "reason", "canary_deployment_id", "consumed_at",
                        )),
                    )
                validation_columns = {
                    row["name"] for row in source.execute(
                        "PRAGMA table_info(candidate_validations)"
                    )
                }
                for row in source_validations:
                    evidence_refs = (
                        row["evidence_refs_json"]
                        if "evidence_refs_json" in validation_columns else "[]"
                    )
                    destination.db.execute(
                        "INSERT INTO candidate_validations "
                        "(model_id,version,status,reasons_json,comparisons_json,validated_by,evidence_refs_json) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (
                            row["model_id"], row["version"], row["status"],
                            row["reasons_json"], row["comparisons_json"],
                            row["validated_by"], evidence_refs,
                        ),
                    )
                for row in source_audit:
                    destination.db.execute(
                        "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) "
                        "VALUES(?,?,?,?,?,?)",
                        tuple(row[key] for key in (
                            "model_id", "action", "from_version", "to_version", "actor", "reason",
                        )),
                    )
            copied_records += (
                (1 if source_deployment is not None else 0)
                + len(source_canaries) + len(source_approvals)
                + len(source_validations) + len(source_audit)
            )
            verification_rows[model_key] = source_artifacts

        destination.close()
        destination = None
        # Verify every model namespace before publishing the workspace root.
        verification = DeploymentController(stage)
        try:
            for model_key, artifacts in verification_rows.items():
                for artifact in artifacts:
                    if verification.artifact_digest(model_key, artifact["version"]) != artifact["sha256"]:
                        raise DeploymentError("migrated artifact failed post-copy verification")
                source_pointer = source.execute(
                    "SELECT current_version FROM deployments WHERE model_id=?", (model_key,),
                ).fetchone()
                if source_pointer is not None:
                    current = verification.current(model_key)
                    if current is None or current["version"] != source_pointer["current_version"]:
                        raise DeploymentError("migrated deployment pointer differs from legacy state")
        finally:
            verification.close()
        (stage / "workspace-migration.json").write_text(
            json.dumps({
                "schema_version": 1,
                "model_keys": list(keys),
                "artifact_count": copied_artifacts,
                "record_count": copied_records,
                "source_preserved": True,
            }, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        os.replace(stage, target)
        return {
            "model_keys": list(keys),
            "artifact_count": copied_artifacts,
            "record_count": copied_records,
            "source_preserved": True,
            "target_root": str(target),
        }
    except Exception:
        if destination is not None:
            destination.close()
        shutil.rmtree(stage, ignore_errors=True)
        raise
    finally:
        source.close()
