"""Evidence-gated, model-agnostic training job orchestration.

ModelGuard stores immutable dataset references and schedules trusted operator-
registered adapters. It never executes user-supplied commands or promotes a
candidate automatically. Adapters are responsible for running inside an
isolated container that enforces the supplied resource policy.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol

from modelguard.lifecycle import RetrainingPolicy


class TrainingError(RuntimeError):
    """A training orchestration or job-state transition failed."""


class TrainingConflictError(TrainingError):
    """An immutable snapshot, idempotency key or candidate version conflicts."""


class TrainingRetryableError(TrainingError):
    """A trusted adapter reports a transient failure safe to retry."""


def _utc(value: str, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is required")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("training metadata must be finite JSON data") from exc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_id(value: str, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
        raise ValueError(f"invalid {label}")
    return value


@dataclass(frozen=True)
class DatasetSnapshot:
    """Immutable pointer to a reproducible external training-data selection.

    source_id is an opaque operator-managed identifier, never a URL or credential.
    ModelGuard does not fetch or store the training data itself.
    """

    snapshot_id: str
    workspace_id: str
    model_id: str
    model_version: str
    source_id: str
    content_sha256: str
    sample_count: int
    window_start: str
    window_end: str
    label_cutoff: str
    evaluation_contract_id: str
    created_by: str
    created_at: str
    feature_schema_version: str | None = None

    def __post_init__(self) -> None:
        for value, label in (
            (self.snapshot_id, "snapshot_id"),
            (self.workspace_id, "workspace_id"),
            (self.model_id, "model_id"),
            (self.model_version, "model_version"),
            (self.evaluation_contract_id, "evaluation_contract_id"),
            (self.created_by, "created_by"),
        ):
            _valid_id(value, label)
        if (
            not isinstance(self.source_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", self.source_id)
            or "://" in self.source_id
        ):
            raise ValueError("source_id must be an opaque non-URL identifier")
        if not isinstance(self.content_sha256, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", self.content_sha256
        ):
            raise ValueError("content_sha256 must be a lowercase sha256 digest")
        if type(self.sample_count) is not int or self.sample_count < 1:
            raise ValueError("sample_count must be a positive integer")
        start = _utc(self.window_start, "window_start")
        end = _utc(self.window_end, "window_end")
        cutoff = _utc(self.label_cutoff, "label_cutoff")
        _utc(self.created_at, "created_at")
        if start >= end:
            raise ValueError("dataset window_start must precede window_end")
        if cutoff < end:
            raise ValueError("label_cutoff must not precede window_end")
        if self.feature_schema_version is not None:
            _valid_id(self.feature_schema_version, "feature_schema_version")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TrainingResourceLimits:
    """Deployment-owned limits passed to a trusted isolated training adapter."""

    cpu_cores: int = 1
    memory_mb: int = 2048
    timeout_seconds: int = 1800
    max_attempts: int = 2
    max_artifact_bytes: int = 1_073_741_824
    network_access: bool = False

    def __post_init__(self) -> None:
        if type(self.cpu_cores) is not int or not 1 <= self.cpu_cores <= 8:
            raise ValueError("cpu_cores must be an integer from 1 to 8")
        if type(self.memory_mb) is not int or not 256 <= self.memory_mb <= 32768:
            raise ValueError("memory_mb must be an integer from 256 to 32768")
        if type(self.timeout_seconds) is not int or not 30 <= self.timeout_seconds <= 3500:
            raise ValueError("timeout_seconds must be an integer from 30 to 3500 to fit the worker lease")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 5:
            raise ValueError("max_attempts must be an integer from 1 to 5")
        if (
            type(self.max_artifact_bytes) is not int
            or not 1024 <= self.max_artifact_bytes <= 10 * 1024 * 1024 * 1024
        ):
            raise ValueError("max_artifact_bytes must be between 1 KiB and 10 GiB")
        if self.network_access is not False:
            raise ValueError("training workers must not have network access")


@dataclass(frozen=True)
class TrainingResult:
    artifact_path: Path
    metrics: Mapping[str, float | int]
    metadata: Mapping[str, Any]
    mlflow_run_id: str | None = None


def load_training_adapter(spec: str) -> TrainingAdapter:
    """Load a trusted operator-installed adapter factory from module:callable."""
    module_name, separator, attribute = spec.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError("training adapter factory must use module:callable syntax")
    module = importlib.import_module(module_name)
    factory = getattr(module, attribute, None)
    if not callable(factory):
        raise ValueError("training adapter factory is not callable")
    adapter = factory()
    if not getattr(adapter, "adapter_id", None):
        raise ValueError("training adapter factory returned an invalid adapter")
    return adapter


class MLflowTracker:
    """Optional MLflow logger; import and dependency are deferred until enabled."""

    def __init__(self, *, tracking_uri: str | None = None, experiment_name: str = "ModelGuard Retraining") -> None:
        if not isinstance(experiment_name, str) or not experiment_name.strip():
            raise ValueError("MLflow experiment name is required")
        self.tracking_uri = tracking_uri
        self.experiment_name = experiment_name

    def log(
        self, *, job_id: str, workspace_id: str, model_id: str,
        snapshot: DatasetSnapshot, candidate_version: str,
        adapter_id: str, adapter_version: str,
        metrics: Mapping[str, float | int], artifact_path: Path,
    ) -> str:
        try:
            import mlflow
        except ImportError as exc:
            raise TrainingError("install the optional modelguard[mlflow] extra to enable MLflow tracking") from exc
        if self.tracking_uri:
            mlflow.set_tracking_uri(self.tracking_uri)
        mlflow.set_experiment(self.experiment_name)
        with mlflow.start_run(run_name=job_id) as run:
            mlflow.set_tags({
                "modelguard.workspace_id": workspace_id,
                "modelguard.model_id": model_id,
                "modelguard.training_job_id": job_id,
                "modelguard.dataset_snapshot_id": snapshot.snapshot_id,
                "modelguard.dataset_sha256": snapshot.content_sha256,
                "modelguard.adapter_id": adapter_id,
                "modelguard.adapter_version": adapter_version,
            })
            mlflow.log_params({
                "candidate_version": candidate_version,
                "dataset_sample_count": snapshot.sample_count,
                "dataset_window_start": snapshot.window_start,
                "dataset_window_end": snapshot.window_end,
                "label_cutoff": snapshot.label_cutoff,
                "evaluation_contract_id": snapshot.evaluation_contract_id,
            })
            mlflow.log_metrics({name: float(value) for name, value in metrics.items()})
            mlflow.log_artifact(str(artifact_path))
            return str(run.info.run_id)


class TrainingAdapter(Protocol):
    """Trusted, deployment-registered isolated runner; never selected from request code."""

    adapter_id: str
    version: str
    isolation_mode: str
    network_access: bool
    enforces_resource_limits: bool

    def run(
        self,
        *,
        job_id: str,
        snapshot: DatasetSnapshot,
        config: Mapping[str, Any],
        output_dir: Path,
        resource_limits: TrainingResourceLimits,
    ) -> TrainingResult: ...


class TrainingJobStore:
    """Durable job/snapshot state stored in the event-store SQLite database."""

    def __init__(self, database_path: str | Path) -> None:
        raw = str(database_path)
        if raw == ":memory:":
            raise ValueError("training orchestration requires a file-backed event store")
        path = Path(raw).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink():
            raise ValueError("training database must not be a symbolic link")
        if not path.exists():
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
        os.chmod(path, 0o600)
        self.path = path.resolve()
        self.db = sqlite3.connect(str(self.path), timeout=5.0, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS training_dataset_snapshots (
                snapshot_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                source_id TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                sample_count INTEGER NOT NULL CHECK(sample_count > 0),
                window_start TEXT NOT NULL,
                window_end TEXT NOT NULL,
                label_cutoff TEXT NOT NULL,
                evaluation_contract_id TEXT NOT NULL,
                feature_schema_version TEXT,
                created_by TEXT NOT NULL,
                created_at TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                PRIMARY KEY(workspace_id, snapshot_id),
                FOREIGN KEY(model_id, model_version)
                    REFERENCES model_versions(model_id, version)
            );
            CREATE TRIGGER IF NOT EXISTS training_snapshots_no_update
                BEFORE UPDATE ON training_dataset_snapshots
                BEGIN SELECT RAISE(ABORT, 'training dataset snapshots are immutable'); END;
            CREATE TRIGGER IF NOT EXISTS training_snapshots_no_delete
                BEFORE DELETE ON training_dataset_snapshots
                BEGIN SELECT RAISE(ABORT, 'training dataset snapshots are immutable'); END;
            CREATE TABLE IF NOT EXISTS training_jobs (
                job_id TEXT PRIMARY KEY,
                workspace_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                retraining_request_id TEXT NOT NULL,
                snapshot_id TEXT NOT NULL,
                adapter_id TEXT NOT NULL,
                adapter_version TEXT NOT NULL,
                candidate_version TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                config_json TEXT NOT NULL,
                resource_limits_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN (
                    'queued','running','succeeded','failed','cancelled'
                )),
                attempt INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL,
                lease_owner TEXT,
                lease_until TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                artifact_sha256 TEXT,
                result_json TEXT,
                error_code TEXT,
                UNIQUE(workspace_id, idempotency_key),
                UNIQUE(workspace_id, model_id, candidate_version),
                FOREIGN KEY(workspace_id, snapshot_id) REFERENCES training_dataset_snapshots(workspace_id, snapshot_id)
            );
            CREATE INDEX IF NOT EXISTS idx_training_jobs_claim
                ON training_jobs(status, lease_until, created_at);
            CREATE TABLE IF NOT EXISTS training_job_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL REFERENCES training_jobs(job_id),
                workspace_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                event_json TEXT NOT NULL,
                previous_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_training_job_events
                ON training_job_events(workspace_id, job_id, sequence);
            CREATE TRIGGER IF NOT EXISTS training_job_events_no_update
                BEFORE UPDATE ON training_job_events
                BEGIN SELECT RAISE(ABORT, 'training job events are append-only'); END;
            CREATE TRIGGER IF NOT EXISTS training_job_events_no_delete
                BEFORE DELETE ON training_job_events
                BEGIN SELECT RAISE(ABORT, 'training job events are append-only'); END;
        """)

    def _append_event(
        self, *, job_id: str, workspace_id: str, event: Mapping[str, Any],
    ) -> None:
        previous = self.db.execute(
            "SELECT entry_hash FROM training_job_events WHERE job_id=? "
            "ORDER BY sequence DESC LIMIT 1", (job_id,),
        ).fetchone()
        previous_hash = previous["entry_hash"] if previous else "0" * 64
        occurred_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        event_json = _json(dict(event))
        body = _json({
            "job_id": job_id, "workspace_id": workspace_id,
            "occurred_at": occurred_at, "event": json.loads(event_json),
            "previous_hash": previous_hash,
        })
        entry_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
        self.db.execute(
            "INSERT INTO training_job_events("
            "job_id,workspace_id,occurred_at,event_json,previous_hash,entry_hash"
            ") VALUES(?,?,?,?,?,?)",
            (job_id, workspace_id, occurred_at, event_json, previous_hash, entry_hash),
        )

    def register_snapshot(self, snapshot: DatasetSnapshot) -> bool:
        payload = snapshot.to_dict()
        serialized = _json(payload)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute(
                "SELECT snapshot_json FROM training_dataset_snapshots "
                "WHERE workspace_id=? AND snapshot_id=?",
                (snapshot.workspace_id, snapshot.snapshot_id),
            ).fetchone()
            if existing is not None:
                if existing["snapshot_json"] == serialized:
                    return False
                raise TrainingConflictError("dataset snapshot is immutable and its ID already exists with different content")
            try:
                self.db.execute(
                    "INSERT INTO training_dataset_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        snapshot.snapshot_id, snapshot.workspace_id, snapshot.model_id,
                        snapshot.model_version, snapshot.source_id, snapshot.content_sha256,
                        snapshot.sample_count, snapshot.window_start, snapshot.window_end,
                        snapshot.label_cutoff, snapshot.evaluation_contract_id,
                        snapshot.feature_schema_version, snapshot.created_by,
                        snapshot.created_at, serialized,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise TrainingConflictError("dataset snapshot conflicts with an existing model/version record") from exc
        return True

    def get_snapshot(self, snapshot_id: str, *, workspace_id: str) -> DatasetSnapshot | None:
        row = self.db.execute(
            "SELECT snapshot_json FROM training_dataset_snapshots "
            "WHERE snapshot_id=? AND workspace_id=?", (snapshot_id, workspace_id),
        ).fetchone()
        return DatasetSnapshot(**json.loads(row["snapshot_json"])) if row else None

    @staticmethod
    def _reject_secret_fields(value: Any) -> None:
        forbidden = ("password", "token", "api_key", "credential", "private_key", "secret")
        if isinstance(value, Mapping):
            for key, nested in value.items():
                if any(part in str(key).casefold() for part in forbidden):
                    raise ValueError("training metadata must not contain credentials or secret material")
                TrainingJobStore._reject_secret_fields(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                TrainingJobStore._reject_secret_fields(nested)

    def create_job(
        self, *, job_id: str, workspace_id: str, model_id: str,
        retraining_request_id: str, snapshot_id: str, adapter_id: str,
        adapter_version: str, candidate_version: str, idempotency_key: str,
        config: Mapping[str, Any], resource_limits: TrainingResourceLimits,
    ) -> str:
        for value, label in (
            (job_id, "job_id"), (workspace_id, "workspace_id"), (model_id, "model_id"),
            (retraining_request_id, "retraining_request_id"), (snapshot_id, "snapshot_id"),
            (adapter_id, "adapter_id"), (adapter_version, "adapter_version"),
            (candidate_version, "candidate_version"),
        ):
            _valid_id(value, label)
        if not isinstance(idempotency_key, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", idempotency_key
        ):
            raise ValueError("idempotency_key must be a bounded opaque identifier")
        config_json = _json(dict(config))
        if len(config_json.encode("utf-8")) > 65536:
            raise ValueError("training config exceeds 64 KiB")
        self._reject_secret_fields(config)
        limits_json = _json(asdict(resource_limits))
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            replay = self.db.execute(
                "SELECT job_id,model_id,retraining_request_id,snapshot_id,adapter_id,"
                "adapter_version,candidate_version,config_json,resource_limits_json "
                "FROM training_jobs WHERE workspace_id=? AND idempotency_key=?",
                (workspace_id, idempotency_key),
            ).fetchone()
            values = (
                model_id, retraining_request_id, snapshot_id, adapter_id, adapter_version,
                candidate_version, config_json, limits_json,
            )
            if replay is not None:
                if tuple(replay[key] for key in (
                    "model_id", "retraining_request_id", "snapshot_id", "adapter_id",
                    "adapter_version", "candidate_version", "config_json",
                    "resource_limits_json",
                )) == values:
                    return replay["job_id"]
                raise TrainingConflictError("training idempotency key was reused with different content")
            try:
                self.db.execute(
                    "INSERT INTO training_jobs("
                    "job_id,workspace_id,model_id,retraining_request_id,snapshot_id,adapter_id,"
                    "adapter_version,candidate_version,idempotency_key,config_json,"
                    "resource_limits_json,status,attempt,max_attempts,created_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',0,?,?)",
                    (
                        job_id, workspace_id, model_id, retraining_request_id, snapshot_id,
                        adapter_id, adapter_version, candidate_version, idempotency_key,
                        config_json, limits_json, resource_limits.max_attempts, now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise TrainingConflictError("training job ID or candidate version is already reserved") from exc
            self._append_event(
                job_id=job_id, workspace_id=workspace_id,
                event={"action": "training_job.queued", "snapshot_id": snapshot_id,
                       "adapter_id": adapter_id, "candidate_version": candidate_version},
            )
        return job_id

    def get_job_by_idempotency(self, *, workspace_id: str, idempotency_key: str) -> str | None:
        row = self.db.execute(
            "SELECT job_id FROM training_jobs WHERE workspace_id=? AND idempotency_key=?",
            (workspace_id, idempotency_key),
        ).fetchone()
        return row["job_id"] if row else None

    def claim_next_job(self, *, worker_id: str, lease_seconds: int = 300) -> dict[str, Any] | None:
        _valid_id(worker_id, "worker_id")
        if type(lease_seconds) is not int or not 30 <= lease_seconds <= 3600:
            raise ValueError("lease_seconds must be between 30 and 3600")
        now = datetime.now(timezone.utc)
        now_text = now.isoformat().replace("+00:00", "Z")
        lease_until = (now + timedelta(seconds=lease_seconds)).isoformat().replace("+00:00", "Z")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            exhausted = self.db.execute(
                "SELECT job_id,workspace_id FROM training_jobs WHERE status='running' "
                "AND lease_until < ? AND attempt >= max_attempts",
                (now_text,),
            ).fetchall()
            for expired in exhausted:
                self.db.execute(
                    "UPDATE training_jobs SET status='failed',finished_at=?,"
                    "error_code='attempts_exhausted',lease_owner=NULL,lease_until=NULL "
                    "WHERE job_id=?",
                    (now_text, expired["job_id"]),
                )
                self._append_event(
                    job_id=expired["job_id"], workspace_id=expired["workspace_id"],
                    event={"action": "training_job.failed", "error_code": "attempts_exhausted"},
                )
            row = self.db.execute(
                "SELECT * FROM training_jobs WHERE status='queued' OR "
                "(status='running' AND lease_until < ? AND attempt < max_attempts) "
                "ORDER BY created_at,job_id LIMIT 1",
                (now_text,),
            ).fetchone()
            if row is None:
                return None
            attempt = row["attempt"] + 1
            self.db.execute(
                "UPDATE training_jobs SET status='running',attempt=?,lease_owner=?,"
                "lease_until=?,started_at=COALESCE(started_at,?) WHERE job_id=?",
                (attempt, worker_id, lease_until, now_text, row["job_id"]),
            )
            self._append_event(
                job_id=row["job_id"], workspace_id=row["workspace_id"],
                event={"action": "training_job.claimed", "worker_id": worker_id,
                       "attempt": attempt, "lease_until": lease_until},
            )
            claimed = self.db.execute(
                "SELECT * FROM training_jobs WHERE job_id=?", (row["job_id"],),
            ).fetchone()
        return dict(claimed)

    def finish_job(
        self, job_id: str, *, workspace_id: str, worker_id: str,
        artifact_sha256: str | None = None, result: Mapping[str, Any] | None = None,
        error_code: str | None = None, retryable: bool = False,
    ) -> str:
        if artifact_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", artifact_sha256):
            raise ValueError("artifact_sha256 must be a lowercase SHA-256 digest")
        if result is not None:
            result_json = _json(dict(result))
            if len(result_json.encode("utf-8")) > 131072:
                raise ValueError("training result metadata exceeds 128 KiB")
        else:
            result_json = None
        if error_code is not None and not re.fullmatch(r"[a-z0-9_]{1,80}", error_code):
            raise ValueError("error_code must be a sanitized code")
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT status,attempt,max_attempts FROM training_jobs "
                "WHERE job_id=? AND workspace_id=? AND lease_owner=?",
                (job_id, workspace_id, worker_id),
            ).fetchone()
            if row is None or row["status"] != "running":
                raise TrainingConflictError("training job lease is not owned by this worker")
            if error_code is None:
                status = "succeeded"
            elif retryable and row["attempt"] < row["max_attempts"]:
                status = "queued"
            else:
                status = "failed"
            self.db.execute(
                "UPDATE training_jobs SET status=?,lease_owner=NULL,lease_until=NULL,"
                "finished_at=?,artifact_sha256=?,result_json=?,error_code=? WHERE job_id=?",
                (status, now, artifact_sha256, result_json, error_code, job_id),
            )
            self._append_event(
                job_id=job_id, workspace_id=workspace_id,
                event={"action": f"training_job.{status}", "artifact_sha256": artifact_sha256,
                       "error_code": error_code, "attempt": row["attempt"]},
            )
        return status

    def cancel_job(self, job_id: str, *, workspace_id: str, actor: str) -> None:
        _valid_id(actor, "actor")
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute(
                "SELECT status FROM training_jobs WHERE job_id=? AND workspace_id=?",
                (job_id, workspace_id),
            ).fetchone()
            if row is None:
                raise LookupError("training job not found")
            if row["status"] != "queued":
                raise TrainingConflictError("only queued jobs can be cancelled")
            changed = self.db.execute(
                "UPDATE training_jobs SET status='cancelled',finished_at=? "
                "WHERE job_id=? AND workspace_id=? AND status='queued'",
                (now, job_id, workspace_id),
            )
            if changed.rowcount != 1:
                raise TrainingConflictError("training job was claimed before cancellation")
            self._append_event(
                job_id=job_id, workspace_id=workspace_id,
                event={"action": "training_job.cancelled", "actor": actor},
            )

    def get_job(self, job_id: str, *, workspace_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT job_id,workspace_id,model_id,retraining_request_id,snapshot_id,"
            "adapter_id,adapter_version,candidate_version,status,attempt,max_attempts,"
            "created_at,started_at,finished_at,artifact_sha256,result_json,error_code "
            "FROM training_jobs WHERE job_id=? AND workspace_id=?",
            (job_id, workspace_id),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["result"] = json.loads(result.pop("result_json")) if result["result_json"] else None
        return result

    def verify_event_chain(self, job_id: str, *, workspace_id: str) -> bool:
        previous = "0" * 64
        rows = self.db.execute(
            "SELECT occurred_at,event_json,previous_hash,entry_hash FROM training_job_events "
            "WHERE job_id=? AND workspace_id=? ORDER BY sequence",
            (job_id, workspace_id),
        ).fetchall()
        for row in rows:
            if row["previous_hash"] != previous:
                return False
            body = _json({
                "job_id": job_id, "workspace_id": workspace_id,
                "occurred_at": row["occurred_at"], "event": json.loads(row["event_json"]),
                "previous_hash": previous,
            })
            expected = hashlib.sha256(body.encode("utf-8")).hexdigest()
            if expected != row["entry_hash"]:
                return False
            previous = expected
        return bool(rows)

    def close(self) -> None:
        self.db.close()


class TrainingOrchestrator:
    """Schedules approved retraining requests and publishes immutable candidates."""

    def __init__(
        self,
        *,
        event_store: Any,
        lifecycle_ledger: Any,
        deployment_controller_for: Any,
        adapters: Mapping[str, TrainingAdapter],
        workspace_root: str | Path,
        retraining_policy: RetrainingPolicy,
        resource_limits: TrainingResourceLimits | None = None,
        mlflow_tracker: MLflowTracker | None = None,
    ) -> None:
        self.event_store = event_store
        self.lifecycle_ledger = lifecycle_ledger
        self.deployment_controller_for = deployment_controller_for
        self.adapters = dict(adapters)
        self.retraining_policy = retraining_policy
        self.resource_limits = resource_limits or TrainingResourceLimits()
        self.mlflow_tracker = mlflow_tracker
        database_path = getattr(event_store, "_database_path", None)
        if not database_path or str(database_path) == ":memory:":
            raise ValueError("training orchestration requires a file-backed event store")
        self.store = TrainingJobStore(database_path)
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.workspace_root, 0o700)

    def register_snapshot(self, snapshot: DatasetSnapshot) -> bool:
        if not self.event_store.has_model_version(
            model_id=snapshot.model_id, version=snapshot.model_version,
        ):
            raise LookupError("dataset snapshot model version is not registered")
        contract = self.event_store.get_evaluation_contract(
            workspace_id=snapshot.workspace_id, model_id=snapshot.model_id,
            contract_id=snapshot.evaluation_contract_id,
        )
        if contract is None:
            raise LookupError("dataset snapshot evaluation contract is not registered")
        if snapshot.feature_schema_version is not None:
            schema = self.event_store.get_feature_schema(
                model_id=snapshot.model_id, model_version=snapshot.model_version,
                schema_version=snapshot.feature_schema_version,
            )
            if schema is None:
                raise LookupError("dataset snapshot feature schema is not registered")
        return self.store.register_snapshot(snapshot)

    def _require_active_approved_policy(self, request: Mapping[str, Any]) -> None:
        policy = self.retraining_policy
        if (
            not policy.enabled
            or request.get("policy_id") != policy.policy_id
            or request.get("policy_version") != policy.version
            or request.get("policy_snapshot") != policy.snapshot()
        ):
            raise TrainingError("approved retraining request does not match the active deployment policy")

    def prepare_training_plan(
        self, *, workspace_id: str, model_id: str, snapshot_id: str,
        adapter_id: str, candidate_version: str, config: Mapping[str, Any],
        expected_model_version: str | None = None,
        check_candidate_exists: bool = True,
    ) -> dict[str, Any]:
        snapshot = self.store.get_snapshot(snapshot_id, workspace_id=workspace_id)
        if snapshot is None or snapshot.model_id != model_id:
            raise TrainingError("dataset snapshot does not match the requested model/workspace")
        if expected_model_version is not None and snapshot.model_version != expected_model_version:
            raise TrainingError("dataset snapshot version does not match the investigated model version")
        adapter = self.adapters.get(adapter_id)
        if (
            adapter is None or getattr(adapter, "adapter_id", None) != adapter_id
            or not isinstance(getattr(adapter, "version", None), str)
            or getattr(adapter, "isolation_mode", None) != "container"
            or getattr(adapter, "network_access", True) is not False
            or getattr(adapter, "enforces_resource_limits", False) is not True
        ):
            raise TrainingError("training adapter does not satisfy the isolated execution contract")
        _valid_id(candidate_version, "candidate_version")
        if check_candidate_exists and self.event_store.has_model_version(
            model_id=model_id, version=candidate_version,
        ):
            raise TrainingConflictError("candidate model version already exists")
        normalized_config = dict(config)
        TrainingJobStore._reject_secret_fields(normalized_config)
        config_json = _json(normalized_config)
        if len(config_json.encode("utf-8")) > 65536:
            raise ValueError("training config exceeds 64 KiB")
        return {
            "snapshot_id": snapshot_id,
            "model_version": snapshot.model_version,
            "adapter_id": adapter.adapter_id,
            "adapter_version": adapter.version,
            "candidate_version": candidate_version,
            "config": normalized_config,
            "config_sha256": hashlib.sha256(config_json.encode("utf-8")).hexdigest(),
            "resource_limits": asdict(self.resource_limits),
        }

    def submit_job(
        self, *, job_id: str, workspace_id: str, retraining_request_id: str,
        snapshot_id: str, adapter_id: str, candidate_version: str,
        idempotency_key: str, config: Mapping[str, Any],
    ) -> str:
        request = self.lifecycle_ledger.get_retraining_request(
            retraining_request_id, workspace_id=workspace_id,
        )
        if request is None or request["status"] != "approved":
            raise TrainingError("training requires an approved retraining request")
        self._require_active_approved_policy(request)
        plan = self.prepare_training_plan(
            workspace_id=workspace_id, model_id=request["model_id"],
            snapshot_id=snapshot_id, adapter_id=adapter_id,
            candidate_version=candidate_version, config=config,
            check_candidate_exists=False,
        )
        if request.get("training_plan") != plan:
            raise TrainingError("approved retraining request does not bind this exact training plan")
        existing_job = self.store.get_job_by_idempotency(
            workspace_id=workspace_id, idempotency_key=idempotency_key,
        )
        if existing_job is None and self.event_store.has_model_version(
            model_id=request["model_id"], version=candidate_version,
        ):
            raise TrainingConflictError("candidate model version already exists")
        return self.store.create_job(
            job_id=job_id, workspace_id=workspace_id, model_id=request["model_id"],
            retraining_request_id=retraining_request_id, snapshot_id=snapshot_id,
            adapter_id=adapter_id, adapter_version=plan["adapter_version"],
            candidate_version=candidate_version, idempotency_key=idempotency_key,
            config=config, resource_limits=self.resource_limits,
        )

    def run_one(self, *, worker_id: str, lease_seconds: int = 3600) -> dict[str, Any] | None:
        if lease_seconds < self.resource_limits.timeout_seconds + 60:
            raise ValueError("worker lease must exceed the adapter timeout by at least 60 seconds")
        job = self.store.claim_next_job(worker_id=worker_id, lease_seconds=lease_seconds)
        if job is None:
            return None
        job_id = job["job_id"]
        workspace_id = job["workspace_id"]
        output_dir: Path | None = None
        try:
            request = self.lifecycle_ledger.get_retraining_request(
                job["retraining_request_id"], workspace_id=workspace_id,
            )
            if request is None or request["status"] != "approved":
                raise TrainingError("retraining approval is no longer active")
            self._require_active_approved_policy(request)
            snapshot = self.store.get_snapshot(job["snapshot_id"], workspace_id=workspace_id)
            if snapshot is None:
                raise TrainingError("immutable dataset snapshot is missing")
            job_config = json.loads(job["config_json"])
            job_limits_json = json.loads(job["resource_limits_json"])
            expected_plan = {
                "snapshot_id": job["snapshot_id"],
                "model_version": snapshot.model_version,
                "adapter_id": job["adapter_id"],
                "adapter_version": job["adapter_version"],
                "candidate_version": job["candidate_version"],
                "config": job_config,
                "config_sha256": hashlib.sha256(job["config_json"].encode("utf-8")).hexdigest(),
                "resource_limits": job_limits_json,
            }
            if request.get("training_plan") != expected_plan:
                raise TrainingError("approved training plan no longer matches the queued job")
            adapter = self.adapters.get(job["adapter_id"])
            if (
                adapter is None or adapter.version != job["adapter_version"]
                or getattr(adapter, "isolation_mode", None) != "container"
                or getattr(adapter, "network_access", True) is not False
                or getattr(adapter, "enforces_resource_limits", False) is not True
            ):
                raise TrainingError("registered isolated training adapter is unavailable")
            workspace_key = hashlib.sha256(workspace_id.encode("utf-8")).hexdigest()
            output_parent = self.workspace_root / workspace_key
            output_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(output_parent, 0o700)
            output_dir = Path(tempfile.mkdtemp(prefix=f"{job_id}.", dir=output_parent))
            os.chmod(output_dir, 0o700)
            job_limits = TrainingResourceLimits(**json.loads(job["resource_limits_json"]))
            if (
                job_limits.cpu_cores > self.resource_limits.cpu_cores
                or job_limits.memory_mb > self.resource_limits.memory_mb
                or job_limits.timeout_seconds > self.resource_limits.timeout_seconds
                or job_limits.max_attempts > self.resource_limits.max_attempts
                or job_limits.max_artifact_bytes > self.resource_limits.max_artifact_bytes
                or job_limits.network_access
            ):
                raise TrainingError("job resource policy exceeds this worker's configured limits")
            result = adapter.run(
                job_id=job_id, snapshot=snapshot,
                config=json.loads(job["config_json"]),
                output_dir=output_dir, resource_limits=job_limits,
            )
            if not isinstance(result, TrainingResult):
                raise TrainingError("training adapter returned an invalid result")
            artifact = Path(result.artifact_path).resolve(strict=True)
            try:
                artifact.relative_to(output_dir.resolve())
            except ValueError as exc:
                raise TrainingError("training artifact must be written inside its isolated output directory") from exc
            if not artifact.is_file():
                raise TrainingError("training adapter did not produce a regular artifact file")
            if artifact.stat().st_size > job_limits.max_artifact_bytes:
                raise TrainingError("training artifact exceeds the configured size limit")
            metrics: dict[str, float | int] = {}
            if len(result.metrics) > 100:
                raise TrainingError("training adapter returned too many metric values")
            for name, value in result.metrics.items():
                if (
                    not isinstance(name, str) or not name.strip() or len(name) > 128
                    or isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    raise TrainingError("training metrics must be named finite numbers")
                metrics[name] = value
            metadata = dict(result.metadata)
            TrainingJobStore._reject_secret_fields(metadata)
            mlflow_run_id = result.mlflow_run_id
            if self.mlflow_tracker is not None:
                mlflow_run_id = self.mlflow_tracker.log(
                    job_id=job_id, workspace_id=workspace_id, model_id=job["model_id"],
                    snapshot=snapshot, candidate_version=job["candidate_version"],
                    adapter_id=adapter.adapter_id, adapter_version=adapter.version,
                    metrics=metrics, artifact_path=artifact,
                )
            result_json = {
                "metrics": metrics,
                "metadata": metadata,
                "mlflow_run_id": mlflow_run_id,
                "dataset_snapshot_id": snapshot.snapshot_id,
                "dataset_sha256": snapshot.content_sha256,
                "adapter_id": adapter.adapter_id,
                "adapter_version": adapter.version,
            }
            serialized_result = _json(result_json)
            if len(serialized_result.encode("utf-8")) > 131072:
                raise TrainingError("training result metadata exceeds 128 KiB")
            if result.mlflow_run_id is not None and (
                not isinstance(result.mlflow_run_id, str) or len(result.mlflow_run_id) > 200
            ):
                raise TrainingError("MLflow run ID is invalid")
            artifact_digest = _sha256(artifact)
            # The candidate version is registered only after the artifact is
            # complete. It is not validated, approved or promoted here.
            self.event_store.register_model_version(
                model_id=job["model_id"], version=job["candidate_version"],
                created_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                metadata={
                    "training_job_id": job_id,
                    "dataset_snapshot_id": snapshot.snapshot_id,
                    "dataset_sha256": snapshot.content_sha256,
                    "adapter_id": adapter.adapter_id,
                    "adapter_version": adapter.version,
                    "artifact_sha256": artifact_digest,
                },
            )
            controller = self.deployment_controller_for(workspace_id)
            published_digest = controller.register_artifact(
                job["model_id"], job["candidate_version"], artifact,
                config={"training_job_id": job_id, "dataset_snapshot_id": snapshot.snapshot_id},
            )
            if published_digest != artifact_digest:
                raise TrainingError("published candidate artifact digest does not match training output")
            self.store.finish_job(
                job_id, workspace_id=workspace_id, worker_id=worker_id,
                artifact_sha256=artifact_digest, result=result_json,
            )
        except TrainingRetryableError:
            try:
                self.store.finish_job(
                    job_id, workspace_id=workspace_id, worker_id=worker_id,
                    error_code="adapter_retryable_failure", retryable=True,
                )
            except TrainingConflictError:
                pass  # another worker acquired the expired lease; do not overwrite it
        except Exception as exc:
            code = "training_execution_failed"
            if isinstance(exc, TrainingError):
                code = "training_policy_or_adapter_error"
            try:
                self.store.finish_job(
                    job_id, workspace_id=workspace_id, worker_id=worker_id,
                    error_code=code, retryable=False,
                )
            except TrainingConflictError:
                pass  # another worker acquired the expired lease; do not overwrite it
        finally:
            if output_dir is not None:
                shutil.rmtree(output_dir, ignore_errors=True)
        return self.store.get_job(job_id, workspace_id=workspace_id)

    def close(self) -> None:
        self.store.close()
