"""Policy-gated model lifecycle primitives.

These primitives are deliberately separate from monitoring and deployment. They
produce explicit, auditable decisions but do not start training or deploy artifacts.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import isfinite
import hashlib
import json
import os
import sqlite3
import tempfile
from functools import wraps
from pathlib import Path
from threading import RLock
from typing import Mapping


def _serialized(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class LifecyclePolicyError(ValueError):
    """A lifecycle action failed a configured safety gate."""


@dataclass(frozen=True)
class RetrainingPolicy:
    policy_id: str
    version: str
    enabled: bool
    min_labeled_samples: int
    require_performance_degradation: bool = True
    allow_drift_only: bool = False
    cooldown_seconds: int = 86400

    def __post_init__(self) -> None:
        if (
            not isinstance(self.policy_id, str) or not self.policy_id.strip()
            or not isinstance(self.version, str) or not self.version.strip()
        ):
            raise LifecyclePolicyError("policy identity is required")
        if type(self.enabled) is not bool:
            raise LifecyclePolicyError("policy enabled must be a boolean")
        if (
            not isinstance(self.min_labeled_samples, int)
            or isinstance(self.min_labeled_samples, bool)
            or self.min_labeled_samples < 1
            or not isinstance(self.cooldown_seconds, int)
            or isinstance(self.cooldown_seconds, bool)
            or self.cooldown_seconds < 0
        ):
            raise LifecyclePolicyError("invalid policy thresholds")
        if (
            type(self.require_performance_degradation) is not bool
            or type(self.allow_drift_only) is not bool
        ):
            raise LifecyclePolicyError("policy flags must be booleans")
        if self.allow_drift_only:
            raise LifecyclePolicyError("drift-only retraining is prohibited")

    def snapshot(self) -> dict[str, object]:
        """Return the complete immutable policy configuration used for a decision."""
        return {
            "enabled": self.enabled,
            "min_labeled_samples": self.min_labeled_samples,
            "require_performance_degradation": self.require_performance_degradation,
            "allow_drift_only": self.allow_drift_only,
            "cooldown_seconds": self.cooldown_seconds,
        }


@dataclass(frozen=True)
class RetrainingDecision:
    status: str
    reasons: tuple[str, ...]
    policy_id: str
    policy_version: str
    authorized_by: str | None = None


@dataclass(frozen=True)
class CanaryPolicy:
    minimum_requests: int
    maximum_error_rate: float
    maximum_p95_latency_ms: float
    maximum_regression: float = 0.0

    def __post_init__(self) -> None:
        if (
            not isinstance(self.minimum_requests, int)
            or isinstance(self.minimum_requests, bool)
            or self.minimum_requests < 1
        ):
            raise LifecyclePolicyError("minimum_requests must be a positive integer")
        for name, value in (
            ("maximum_error_rate", self.maximum_error_rate),
            ("maximum_regression", self.maximum_regression),
            ("maximum_p95_latency_ms", self.maximum_p95_latency_ms),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
                raise LifecyclePolicyError(f"{name} must be a finite number")
        for value in (self.maximum_error_rate, self.maximum_regression):
            if not 0 <= value <= 1:
                raise LifecyclePolicyError("rate thresholds must be in [0, 1]")
        if self.maximum_p95_latency_ms < 0:
            raise LifecyclePolicyError("latency threshold must be non-negative")


@dataclass(frozen=True)
class CanaryResult:
    status: str
    reasons: tuple[str, ...]
    requests: int
    error_rate: float | None
    p95_latency_ms: float | None
    regression: float | None


class LifecycleLedger:
    """Durable local ledger for policy decisions, approvals and canary outcomes.

    Audit rows form a SHA-256 chain. This is tamper-evident within this SQLite
    database, not a substitute for off-host immutable audit storage.
    """

    def __init__(self, database: str | Path) -> None:
        self._lock = RLock()
        self._database_path = str(database)
        self.db = sqlite3.connect(str(database), timeout=10, isolation_level=None, check_same_thread=False)
        if self._database_path != ":memory:":
            os.chmod(self._database_path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS lifecycle_audit (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                details_json TEXT NOT NULL,
                previous_hash TEXT NOT NULL,
                event_hash TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS retraining_requests (
                request_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                investigation_id TEXT NOT NULL,
                policy_id TEXT NOT NULL,
                policy_version TEXT NOT NULL,
                status TEXT NOT NULL,
                reasons_json TEXT NOT NULL,
                requested_by TEXT NOT NULL,
                approved_by TEXT,
                created_at TEXT NOT NULL,
                approved_at TEXT,
                PRIMARY KEY(workspace_id, request_id)
            );
            CREATE TABLE IF NOT EXISTS canary_checks (
                deployment_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reasons_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                checked_at TEXT NOT NULL,
                checked_by TEXT NOT NULL,
                PRIMARY KEY(workspace_id, deployment_id)
            );
            CREATE TABLE IF NOT EXISTS candidate_validations (
                candidate_id TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                model_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reasons_json TEXT NOT NULL,
                comparisons_json TEXT NOT NULL,
                validated_by TEXT NOT NULL,
                validated_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id, candidate_id)
            );
        """)
        columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(candidate_validations)")
        }
        if "evidence_refs_json" not in columns:
            self.db.execute(
                "ALTER TABLE candidate_validations "
                "ADD COLUMN evidence_refs_json TEXT NOT NULL DEFAULT '[]'"
            )
        retraining_columns = {
            row["name"] for row in self.db.execute("PRAGMA table_info(retraining_requests)")
        }
        if "policy_json" not in retraining_columns:
            self.db.execute(
                "ALTER TABLE retraining_requests ADD COLUMN policy_json TEXT NOT NULL DEFAULT '{}'"
            )
        if "training_plan_json" not in retraining_columns:
            self.db.execute(
                "ALTER TABLE retraining_requests ADD COLUMN training_plan_json TEXT NOT NULL DEFAULT '{}'"
            )
        self.db.execute("""
            CREATE TRIGGER IF NOT EXISTS retraining_training_plan_immutable
            BEFORE UPDATE OF training_plan_json ON retraining_requests
            WHEN OLD.training_plan_json != NEW.training_plan_json
            BEGIN SELECT RAISE(ABORT, 'retraining training plan is immutable'); END
        """)
        if "decision_context_json" not in columns:
            self.db.execute(
                "ALTER TABLE candidate_validations "
                "ADD COLUMN decision_context_json TEXT NOT NULL DEFAULT '{}'"
            )

    @_serialized
    def _append(self, *, actor: str, action: str, subject_id: str,
                details: Mapping[str, object]) -> str:
        previous = self.db.execute(
            "SELECT event_hash FROM lifecycle_audit ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        previous_hash = previous["event_hash"] if previous else "0" * 64
        occurred_at = datetime.now(timezone.utc).isoformat()
        details_json = json.dumps(details, sort_keys=True, separators=(",", ":"), allow_nan=False)
        canonical = json.dumps(
            [occurred_at, actor, action, subject_id, details_json, previous_hash],
            separators=(",", ":"), ensure_ascii=False,
        )
        digest = sha256(canonical.encode()).hexdigest()
        self.db.execute(
            "INSERT INTO lifecycle_audit(occurred_at,actor,action,subject_id,details_json,previous_hash,event_hash) VALUES(?,?,?,?,?,?,?)",
            (occurred_at, actor, action, subject_id, details_json, previous_hash, digest),
        )
        return digest

    @staticmethod
    def _training_plan_json(training_plan: Mapping[str, object] | None) -> str:
        if training_plan is None:
            training_plan = {}
        if not isinstance(training_plan, Mapping):
            raise LifecyclePolicyError("training plan must be an object")
        forbidden = ("password", "token", "api_key", "credential", "private_key", "secret")
        def inspect(value: object) -> None:
            if isinstance(value, Mapping):
                for key, nested in value.items():
                    if any(part in str(key).casefold() for part in forbidden):
                        raise LifecyclePolicyError("training plan must not contain credentials or secret material")
                    inspect(nested)
            elif isinstance(value, (list, tuple)):
                for nested in value:
                    inspect(nested)
        inspect(training_plan)
        try:
            serialized = json.dumps(
                dict(training_plan), sort_keys=True, separators=(",", ":"), allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise LifecyclePolicyError("training plan must be finite JSON data") from exc
        if len(serialized.encode("utf-8")) > 65536:
            raise LifecyclePolicyError("training plan exceeds 64 KiB")
        return serialized

    @_serialized
    def authorize_retraining(
        self, *, request_id: str, workspace_id: str, model_id: str,
        investigation_id: str, requested_by: str, policy: RetrainingPolicy,
        investigation_status: str, performance_status: str,
        labeled_samples: int, last_retraining_at: str | None = None,
        training_plan: Mapping[str, object] | None = None,
    ) -> RetrainingDecision:
        reasons: list[str] = []
        if not policy.enabled:
            reasons.append("retraining_disabled")
        if investigation_status != "degraded":
            reasons.append("investigation_not_degraded")
        if policy.require_performance_degradation and performance_status != "degraded":
            reasons.append("performance_degradation_required")
        if performance_status == "unknown":
            reasons.append("performance_evidence_unknown")
        if (
            not isinstance(labeled_samples, int) or isinstance(labeled_samples, bool)
            or labeled_samples < policy.min_labeled_samples
        ):
            reasons.append("insufficient_labeled_samples")
        if last_retraining_at:
            try:
                previous = datetime.fromisoformat(last_retraining_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise LifecyclePolicyError("invalid last_retraining_at") from exc
            if previous.tzinfo is None:
                raise LifecyclePolicyError("last_retraining_at must include timezone")
            if datetime.now(timezone.utc) - previous < timedelta(seconds=policy.cooldown_seconds):
                reasons.append("retraining_cooldown_active")
        status = "eligible_for_approval" if not reasons else "denied"
        decision = RetrainingDecision(status, tuple(reasons), policy.policy_id, policy.version)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            policy_json = json.dumps(
                policy.snapshot(), sort_keys=True, separators=(",", ":"), allow_nan=False,
            )
            training_plan_json = self._training_plan_json(training_plan)
            self.db.execute(
                "INSERT INTO retraining_requests("
                "request_id,workspace_id,model_id,investigation_id,policy_id,policy_version,"
                "status,reasons_json,requested_by,approved_by,created_at,approved_at,policy_json,"
                "training_plan_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, workspace_id, model_id, investigation_id, policy.policy_id,
                 policy.version, status, json.dumps(reasons), requested_by, None,
                 datetime.now(timezone.utc).isoformat(), None, policy_json, training_plan_json),
            )
            self._append(
                actor=requested_by, action="retraining.authorization_evaluated",
                subject_id=request_id,
                details={"workspace_id": workspace_id, "model_id": model_id,
                         "investigation_id": investigation_id, "policy_id": policy.policy_id,
                         "policy_version": policy.version, "policy": policy.snapshot(),
                         "status": status, "reasons": reasons,
                         "labeled_samples": labeled_samples,
                         "training_plan_sha256": hashlib.sha256(training_plan_json.encode("utf-8")).hexdigest()},
            )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return decision

    @_serialized
    def last_approved_retraining_at(self, *, workspace_id: str, model_id: str) -> str | None:
        row = self.db.execute(
            "SELECT MAX(approved_at) AS approved_at FROM retraining_requests "
            "WHERE workspace_id=? AND model_id=? AND status='approved'",
            (workspace_id, model_id),
        ).fetchone()
        return row["approved_at"] if row and row["approved_at"] else None

    @_serialized
    def get_retraining_request(self, request_id: str, *, workspace_id: str) -> dict[str, object] | None:
        row = self.db.execute(
            "SELECT request_id, workspace_id, model_id, investigation_id, status, "
            "policy_id, policy_version, policy_json, training_plan_json "
            "FROM retraining_requests WHERE request_id=? AND workspace_id=?",
            (request_id, workspace_id),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["policy_snapshot"] = json.loads(result.pop("policy_json"))
        result["training_plan"] = json.loads(result.pop("training_plan_json"))
        return result

    @_serialized
    def approve_retraining(
        self, request_id: str, *, workspace_id: str,
        approved_by: str, reason: str, policy: RetrainingPolicy,
    ) -> None:
        """Approve only under the current policy, with separation of duties and cooldown."""
        if not isinstance(approved_by, str) or not approved_by.strip() or not isinstance(reason, str) or not reason.strip():
            raise LifecyclePolicyError("approver and approval reason are required")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                "SELECT status, requested_by, model_id, policy_id, policy_version, policy_json, training_plan_json "
                "FROM retraining_requests WHERE request_id=? AND workspace_id=?",
                (request_id, workspace_id),
            ).fetchone()
            if row is None:
                raise LifecyclePolicyError("request not found")
            if row["status"] != "eligible_for_approval":
                raise LifecyclePolicyError("request is not eligible for approval")
            if row["requested_by"] == approved_by:
                raise LifecyclePolicyError("requester cannot approve their own retraining request")
            if not policy.enabled:
                raise LifecyclePolicyError("retraining is disabled by the active deployment policy")
            if (row["policy_id"], row["policy_version"]) != (policy.policy_id, policy.version):
                raise LifecyclePolicyError("request was evaluated under a different deployment policy")
            policy_json = json.dumps(
                policy.snapshot(), sort_keys=True, separators=(",", ":"), allow_nan=False,
            )
            if row["policy_json"] != policy_json:
                raise LifecyclePolicyError("deployment policy configuration changed after authorization")
            approved_time = datetime.now(timezone.utc)
            if policy.cooldown_seconds:
                previous = self.db.execute(
                    "SELECT MAX(approved_at) AS approved_at FROM retraining_requests "
                    "WHERE workspace_id=? AND model_id=? AND status='approved'",
                    (workspace_id, row["model_id"]),
                ).fetchone()
                if previous and previous["approved_at"]:
                    try:
                        previous_time = datetime.fromisoformat(
                            previous["approved_at"].replace("Z", "+00:00"),
                        )
                    except ValueError as exc:
                        raise LifecyclePolicyError("invalid previous approval timestamp") from exc
                    if previous_time.tzinfo is None:
                        raise LifecyclePolicyError("previous approval timestamp must include timezone")
                    if approved_time - previous_time < timedelta(seconds=policy.cooldown_seconds):
                        raise LifecyclePolicyError("retraining cooldown is active at approval time")
            approved_at = approved_time.isoformat()
            self.db.execute(
                "UPDATE retraining_requests SET status='approved',approved_by=?,approved_at=? "
                "WHERE request_id=? AND workspace_id=?",
                (approved_by, approved_at, request_id, workspace_id),
            )
            self._append(actor=approved_by, action="retraining.approved",
                         subject_id=request_id,
                         details={"workspace_id": workspace_id, "reason": reason,
                                  "policy_id": policy.policy_id,
                                  "policy_version": policy.version,
                                  "policy": policy.snapshot(),
                                  "training_plan_sha256": hashlib.sha256(
                                      row["training_plan_json"].encode("utf-8")
                                  ).hexdigest()})
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    @_serialized
    def record_candidate_validation(
        self, *, candidate_id: str, workspace_id: str, model_id: str,
        status: str, reasons: tuple[str, ...],
        comparisons: Mapping[str, Mapping[str, float]], validated_by: str,
        evidence_refs: tuple[str, ...] = (),
        decision_context: Mapping[str, object] | None = None,
    ) -> None:
        if status not in {"approved", "rejected", "inconclusive"}:
            raise LifecyclePolicyError("unsupported candidate validation status")
        if decision_context is None:
            decision_context = {}
        if not isinstance(decision_context, Mapping):
            raise LifecyclePolicyError("candidate decision context must be an object")
        validated_at = datetime.now(timezone.utc).isoformat()
        if (
            not isinstance(evidence_refs, tuple)
            or any(not isinstance(value, str) or not value.strip() or len(value) > 200
                   for value in evidence_refs)
            or len(set(evidence_refs)) != len(evidence_refs)
        ):
            raise LifecyclePolicyError("evidence_refs must be unique bounded identifiers")
        reasons_json = json.dumps(reasons)
        comparisons_json = json.dumps(comparisons, sort_keys=True, allow_nan=False)
        evidence_refs_json = json.dumps(evidence_refs)
        decision_context_json = json.dumps(
            decision_context, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        self.db.execute("BEGIN IMMEDIATE")
        try:
            existing = self.db.execute(
                "SELECT workspace_id,model_id,status,reasons_json,comparisons_json,"
                "evidence_refs_json,decision_context_json "
                "FROM candidate_validations WHERE candidate_id=? AND workspace_id=?",
                (candidate_id, workspace_id),
            ).fetchone()
            values = (
                workspace_id, model_id, status, reasons_json,
                comparisons_json, evidence_refs_json, decision_context_json,
            )
            if existing is not None:
                if tuple(existing) != values:
                    raise LifecyclePolicyError("candidate validation record is immutable")
                self.db.execute("COMMIT")
                return
            self.db.execute(
                "INSERT INTO candidate_validations("
                "candidate_id,workspace_id,model_id,status,reasons_json,comparisons_json,"
                "evidence_refs_json,validated_by,validated_at,decision_context_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?)",
                (candidate_id, workspace_id, model_id, status, reasons_json,
                 comparisons_json, evidence_refs_json, validated_by, validated_at,
                 decision_context_json),
            )
            self._append(actor=validated_by, action="candidate.validation_completed",
                         subject_id=candidate_id,
                         details={"workspace_id": workspace_id, "model_id": model_id,
                                  "status": status, "reasons": reasons,
                                  "comparisons": comparisons,
                                  "evidence_refs": evidence_refs,
                                  "decision_context": decision_context})
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    @_serialized
    def get_candidate_validation(
        self, candidate_id: str, *, workspace_id: str,
    ) -> dict[str, object] | None:
        row = self.db.execute(
            "SELECT candidate_id,workspace_id,model_id,status,reasons_json,"
            "comparisons_json,evidence_refs_json,validated_by,validated_at,decision_context_json "
            "FROM candidate_validations WHERE candidate_id=? AND workspace_id=?",
            (candidate_id, workspace_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "candidate_id": row["candidate_id"], "workspace_id": row["workspace_id"],
            "model_id": row["model_id"], "status": row["status"],
            "reasons": json.loads(row["reasons_json"]),
            "comparisons": json.loads(row["comparisons_json"]),
            "evidence_refs": tuple(json.loads(row["evidence_refs_json"])),
            "decision_context": json.loads(row["decision_context_json"]),
            "validated_by": row["validated_by"], "validated_at": row["validated_at"],
        }

    @_serialized
    def record_canary(
        self, *, deployment_id: str, workspace_id: str,
        model_id: str, checked_by: str, policy: CanaryPolicy,
        requests: int, errors: int, p95_latency_ms: float,
        regression: float,
        evidence_source: str = "caller_supplied_metrics",
    ) -> CanaryResult:
        if (
            not isinstance(requests, int) or isinstance(requests, bool)
            or not isinstance(errors, int) or isinstance(errors, bool)
            or requests < 0 or errors < 0 or errors > requests
        ):
            raise LifecyclePolicyError("invalid canary request/error counts")
        if evidence_source not in {
            "caller_supplied_metrics", "verified_signed_workspace_agent_telemetry",
        }:
            raise LifecyclePolicyError("unsupported canary evidence source")
        for name, value in (("p95_latency_ms", p95_latency_ms), ("regression", regression)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
                raise LifecyclePolicyError(f"{name} must be a finite number")
        if p95_latency_ms < 0 or not 0 <= regression <= 1:
            raise LifecyclePolicyError("invalid canary metrics")
        if requests < policy.minimum_requests:
            result = CanaryResult("inconclusive", ("insufficient_canary_traffic",),
                                  requests, None if not requests else errors / requests,
                                  p95_latency_ms, regression)
        else:
            error_rate = errors / requests
            reasons = []
            if error_rate > policy.maximum_error_rate:
                reasons.append("canary_error_rate_exceeded")
            if p95_latency_ms > policy.maximum_p95_latency_ms:
                reasons.append("canary_latency_exceeded")
            if regression > policy.maximum_regression:
                reasons.append("canary_regression_exceeded")
            result = CanaryResult("failed" if reasons else "passed", tuple(reasons),
                                  requests, error_rate, p95_latency_ms, regression)
        metrics = {
            "evidence_source": evidence_source,
            "observed": {
                "requests": requests, "errors": errors,
                "error_rate": result.error_rate, "p95_latency_ms": p95_latency_ms,
                "regression": regression,
            },
            "policy": {
                "minimum_requests": policy.minimum_requests,
                "maximum_error_rate": policy.maximum_error_rate,
                "maximum_p95_latency_ms": policy.maximum_p95_latency_ms,
                "maximum_regression": policy.maximum_regression,
            },
        }
        self.db.execute("BEGIN IMMEDIATE")
        try:
            reasons_json = json.dumps(result.reasons)
            metrics_json = json.dumps(metrics, allow_nan=False, sort_keys=True)
            existing = self.db.execute(
                "SELECT model_id,status,reasons_json,metrics_json,checked_by FROM canary_checks "
                "WHERE workspace_id=? AND deployment_id=?",
                (workspace_id, deployment_id),
            ).fetchone()
            expected = (model_id, result.status, reasons_json, metrics_json, checked_by)
            if existing is not None:
                if tuple(existing) != expected:
                    raise LifecyclePolicyError("canary evidence is immutable; use a new deployment_id")
                self.db.execute("COMMIT")
                return result
            self.db.execute(
                "INSERT INTO canary_checks VALUES(?,?,?,?,?,?,?,?)",
                (deployment_id, workspace_id, model_id, result.status,
                 reasons_json, metrics_json, datetime.now(timezone.utc).isoformat(),
                 checked_by),
            )
            self._append(actor=checked_by, action="deployment.canary_checked",
                         subject_id=deployment_id,
                         details={"workspace_id": workspace_id, "model_id": model_id,
                                  "status": result.status, "reasons": result.reasons,
                                  "metrics": metrics})
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return result

    @_serialized
    def verify_audit_chain(self) -> bool:
        previous = "0" * 64
        for row in self.db.execute("SELECT * FROM lifecycle_audit ORDER BY seq"):
            canonical = json.dumps(
                [row["occurred_at"], row["actor"], row["action"], row["subject_id"],
                 row["details_json"], previous],
                separators=(",", ":"), ensure_ascii=False,
            )
            expected = sha256(canonical.encode()).hexdigest()
            if row["previous_hash"] != previous or row["event_hash"] != expected:
                return False
            previous = expected
        return True


    @_serialized
    def backup_to(self, destination: str | Path) -> Path:
        """Create an integrity-checked, atomic backup of the lifecycle ledger."""
        target = Path(destination).expanduser().resolve()
        if self._database_path != ":memory:" and target == Path(self._database_path).expanduser().resolve():
            raise ValueError("backup destination must differ from the active lifecycle database")
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".lifecycle-", suffix=".tmp", dir=target.parent)
        os.close(descriptor)
        try:
            backup = sqlite3.connect(temporary)
            try:
                self.db.backup(backup)
                integrity = backup.execute("PRAGMA integrity_check").fetchone()
                if integrity is None or integrity[0] != "ok":
                    raise RuntimeError("lifecycle backup integrity check failed")
            finally:
                backup.close()
            os.replace(temporary, target)
            return target
        except Exception:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise

    @_serialized
    def health_check(self) -> None:
        """Raise a SQLite error when the lifecycle ledger cannot serve reads."""
        self.db.execute("SELECT 1").fetchone()

    @_serialized
    def close(self) -> None:
        self.db.close()
