"""Optional FastAPI registry and ingestion app; install modelguard[api] to use it."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import hashlib
import time
import tempfile
import shutil
import threading
from math import ceil, isfinite
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

try:
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, Field, StrictFloat, StrictInt
except ImportError as exc:  # pragma: no cover - exercised in minimal installs
    raise ImportError("Install ModelGuard API dependencies with: pip install 'modelguard[api]'") from exc

from modelguard.oidc import OIDCAuthenticationError, OIDCVerifier
from modelguard.storage import SQLiteEventStore
from modelguard.lifecycle import (
    CanaryPolicy, LifecycleLedger, LifecyclePolicyError, RetrainingPolicy,
)
from modelguard.validation import MetricConstraint, ValidationResult, validate_candidate
from modelguard.security import (
    Principal, ROLE_PERMISSIONS, api_key_id, hash_api_key, issue_api_key, require_role,
)
from modelguard.storage.sqlite import EventConflictError, RegistryConflictError
from modelguard.notifications import NotificationService, NotificationConfigurationError
from modelguard.deployment import DeploymentController, DeploymentError
from modelguard.evaluation import assess_window_contract_comparability
from modelguard.schemas import FeatureSchemaValidationError, validate_feature_schema, validate_features
from modelguard.monitoring.block_bootstrap import compare_paired_block_bootstrap
from modelguard.monitoring.evidence import (
    compare_aggregate_profiles, confidence_reliability, correlate_evidence,
)
from modelguard.training import (
    DatasetSnapshot, TrainingError, TrainingOrchestrator, TrainingResourceLimits,
    TrainingAdapter, load_training_adapter,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class NotificationDestinationIn(BaseModel):
    destination_id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=120)
    endpoint_url: str = Field(min_length=1, max_length=2048)
    secret: str = Field(min_length=16, max_length=4096)
    enabled: bool = True
    minimum_severity: str = "warning"
    max_attempts: int = Field(default=5, ge=1, le=20)
    backoff_seconds: int = Field(default=30, ge=1, le=3600)


class NotificationUpdateIn(BaseModel):
    enabled: bool
    minimum_severity: str = "warning"
    max_attempts: int = Field(default=5, ge=1, le=20)
    backoff_seconds: int = Field(default=30, ge=1, le=3600)


class RequestBodyLimitMiddleware:
    """Bound request buffering for authenticated API endpoints, including chunked bodies."""

    def __init__(self, app, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or not scope.get("path", "").startswith("/api/v1/"):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        declared_length = headers.get(b"content-length")
        if declared_length is not None:
            try:
                length = int(declared_length)
            except ValueError:
                response = JSONResponse(
                    status_code=400, content={"detail": "invalid Content-Length"},
                )
                await response(scope, receive, send)
                return
            if length < 0:
                response = JSONResponse(
                    status_code=400, content={"detail": "invalid Content-Length"},
                )
                await response(scope, receive, send)
                return
            if length > self.max_bytes:
                response = JSONResponse(
                    status_code=413,
                    content={"detail": "request body exceeds configured limit"},
                )
                await response(scope, receive, send)
                return

        messages = []
        total_bytes = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                messages.append(message)
                continue
            total_bytes += len(message.get("body", b""))
            if total_bytes > self.max_bytes:
                response = JSONResponse(
                    status_code=413,
                    content={"detail": "request body exceeds configured limit"},
                )
                await response(scope, receive, send)
                return
            messages.append(message)
            if not message.get("more_body", False):
                break

        async def replay_receive():
            if messages:
                return messages.pop(0)
            return await receive()

        await self.app(scope, replay_receive, send)


class ModelIn(BaseModel):
    model_id: str = Field(min_length=1, max_length=200)
    display_name: str = Field(min_length=1, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ModelVersionIn(BaseModel):
    version: str = Field(min_length=1, max_length=100)
    metadata: dict[str, Any] = Field(default_factory=dict)


class FeatureSchemaIn(BaseModel):
    schema_version: str = Field(min_length=1, max_length=100)
    schema_definition: dict[str, Any] = Field(alias="schema")


class EvaluationContractIn(BaseModel):
    contract_id: str = Field(min_length=1, max_length=200)
    contract: dict[str, Any]


class ExecutionAttestationIn(BaseModel):
    key_id: str = Field(min_length=1, max_length=128)
    signature: str = Field(min_length=1, max_length=128)
    evaluator_version: str = Field(min_length=1, max_length=128)
    evaluator_image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class EvaluationRunIn(BaseModel):
    run_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    contract_id: str = Field(min_length=1, max_length=200)
    performance_kind: str
    window_start: str = Field(min_length=1, max_length=64)
    window_end: str = Field(min_length=1, max_length=64)
    labels_as_of: str = Field(min_length=1, max_length=64)
    minimum_sample_size: int = Field(default=30, ge=1, le=100000)
    execution_attestation: ExecutionAttestationIn | None = None


class TrainingDatasetSnapshotIn(BaseModel):
    snapshot_id: str = Field(min_length=1, max_length=128)
    model_id: str = Field(min_length=1, max_length=128)
    model_version: str = Field(min_length=1, max_length=128)
    source_id: str = Field(min_length=1, max_length=128)
    content_sha256: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    sample_count: StrictInt = Field(gt=0)
    window_start: str = Field(min_length=1, max_length=64)
    window_end: str = Field(min_length=1, max_length=64)
    label_cutoff: str = Field(min_length=1, max_length=64)
    evaluation_contract_id: str = Field(min_length=1, max_length=128)
    feature_schema_version: str | None = Field(default=None, max_length=128)


class TrainingJobIn(BaseModel):
    snapshot_id: str = Field(min_length=1, max_length=128)
    adapter_id: str = Field(min_length=1, max_length=128)
    candidate_version: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=200)
    config: dict[str, Any] = Field(default_factory=dict)


class PredictionIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    prediction_id: str = Field(min_length=1, max_length=200)
    occurred_at: str = Field(min_length=1, max_length=64)
    prediction: Any
    confidence: float | None = Field(default=None, ge=0, le=1)
    evaluation_contract_id: str | None = Field(default=None, min_length=1, max_length=200)
    cohort_member_fingerprint: str | None = Field(
        default=None, pattern=r"^sha256:[0-9a-f]{64}$",
    )
    features: dict[str, Any] | None = None
    schema_version: str | None = Field(default=None, min_length=1, max_length=100)


class LabelIn(BaseModel):
    model_id: str = Field(min_length=1, max_length=200)
    prediction_id: str = Field(min_length=1, max_length=200)
    label: Any
    observed_at: str = Field(min_length=1, max_length=64)
    source: str = Field(default="ground-truth", min_length=1, max_length=200)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


class ReferenceProfileIn(BaseModel):
    profile_id: str = Field(min_length=1, max_length=200)
    features: dict[str, Any]


class DriftCompareIn(BaseModel):
    profile_id: str = Field(min_length=1, max_length=200)
    current_features: dict[str, Any]
    min_samples: int = Field(default=30, ge=1, le=100000)
    warning_psi: float = Field(default=0.1, ge=0)
    critical_psi: float = Field(default=0.25, ge=0)


class OperationalEventIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    component: str = Field(min_length=1, max_length=100)
    status: str
    occurred_at: str = Field(min_length=1, max_length=64)
    latency_ms: float | None = Field(default=None, ge=0)
    error_code: str | None = Field(default=None, max_length=100)


class InvestigationIn(BaseModel):
    investigation_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    window_start: str = Field(min_length=1, max_length=64)
    window_end: str = Field(min_length=1, max_length=64)
    signals: dict[str, str]
    evidence_refs: list[str] = Field(default_factory=list)


class InvestigationPolicyIn(BaseModel):
    policy_id: str = Field(min_length=1, max_length=100)
    policy_version: str = Field(min_length=1, max_length=100)
    min_labeled_samples: int = Field(default=30, ge=1, le=10000)
    min_operational_events: int = Field(default=30, ge=1, le=100000)
    min_drift_samples: int = Field(default=30, ge=1, le=100000)
    drift_warning_psi: float = Field(default=0.1, ge=0, le=10)
    drift_critical_psi: float = Field(default=0.25, ge=0, le=10)
    failure_rate_warning: float = Field(default=0.05, ge=0, le=1)
    failure_rate_critical: float = Field(default=0.2, ge=0, le=1)
    max_p95_latency_ms: float | None = Field(default=None, ge=0)
    classification_min_accuracy: float | None = Field(default=None, ge=0, le=1)
    regression_max_mae: float | None = Field(default=None, ge=0)


class EvidenceInvestigationIn(BaseModel):
    investigation_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    policy_id: str = Field(min_length=1, max_length=100)
    policy_version: str = Field(min_length=1, max_length=100)
    profile_id: str = Field(min_length=1, max_length=200)
    contract_id: str = Field(min_length=1, max_length=200)
    performance_kind: str
    window_start: str = Field(min_length=1, max_length=64)
    window_end: str = Field(min_length=1, max_length=64)
    labels_as_of: str = Field(min_length=1, max_length=64)
    current_features: dict[str, Any]


class APIKeyCreateIn(BaseModel):
    role: str = Field(min_length=1, max_length=32)
    expires_at: str | None = Field(default=None, max_length=64)


class WorkspaceCreateIn(BaseModel):
    workspace_id: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=200)


class WorkspaceMembershipIn(BaseModel):
    subject: str = Field(min_length=1, max_length=255)
    role: str = Field(min_length=1, max_length=32)


class RetentionPolicyIn(BaseModel):
    data_class: str
    policy_version: str = Field(min_length=1, max_length=100)
    retention_days: int = Field(ge=1, le=36500)
    enabled: bool = True


class RetentionApplyIn(BaseModel):
    data_class: str
    policy_version: str = Field(min_length=1, max_length=100)


class RetentionHoldIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    reason_code: str = Field(min_length=1, max_length=100)


class TrainingPlanIn(BaseModel):
    snapshot_id: str = Field(min_length=1, max_length=128)
    adapter_id: str = Field(min_length=1, max_length=128)
    candidate_version: str = Field(min_length=1, max_length=128)
    config: dict[str, Any] = Field(default_factory=dict)


class RetrainingAuthorizationIn(BaseModel):
    request_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    investigation_id: str = Field(min_length=1, max_length=200)
    training_plan: TrainingPlanIn | None = None


class LifecycleApprovalIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class CandidateValidationIn(BaseModel):
    candidate_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    incumbent_run_id: str | None = Field(default=None, min_length=1, max_length=200)
    candidate_run_id: str | None = Field(default=None, min_length=1, max_length=200)
    incumbent_metrics: dict[str, StrictFloat | StrictInt] | None = None
    candidate_metrics: dict[str, StrictFloat | StrictInt] | None = None
    constraints: dict[str, dict[str, Any]]
    baseline_sample_size: StrictInt | None = Field(default=None, ge=0)
    candidate_sample_size: StrictInt | None = Field(default=None, ge=0)
    minimum_sample_size: StrictInt = Field(default=30, ge=1)
    confidence: float = Field(default=0.95, ge=0.5, le=0.999, strict=True)
    bootstrap_resamples: int = Field(default=2000, ge=200, le=100000, strict=True)
    temporal_policy: str = Field(default="independent_pairs", min_length=1, max_length=40, strict=True)
    block_length: int | None = Field(default=None, ge=2, le=100000, strict=True)
    multiple_testing_family_id: str | None = Field(default=None, min_length=1, max_length=200, strict=True)
    multiple_testing_family_size: int = Field(default=1, ge=1, le=20, strict=True)


class CanaryTelemetryAttestationIn(BaseModel):
    key_id: str = Field(min_length=1, max_length=128)
    signature: str = Field(min_length=1, max_length=256)
    agent_version: str = Field(min_length=1, max_length=128)
    agent_image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class CanaryCheckIn(BaseModel):
    deployment_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    window_start: str = Field(min_length=1, max_length=64)
    window_end: str = Field(min_length=1, max_length=64)
    minimum_requests: StrictInt = Field(ge=1)
    maximum_error_rate: StrictFloat | StrictInt = Field(ge=0, le=1)
    maximum_p95_latency_ms: StrictFloat | StrictInt = Field(ge=0)
    maximum_regression: StrictFloat | StrictInt = Field(default=0, ge=0, le=1)
    requests: StrictInt = Field(ge=0)
    errors: StrictInt = Field(ge=0)
    p95_latency_ms: StrictFloat | StrictInt = Field(ge=0)
    regression: StrictFloat | StrictInt = Field(ge=0, le=1)
    telemetry_attestation: CanaryTelemetryAttestationIn


class DeploymentApprovalIn(BaseModel):
    candidate_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    canary_deployment_id: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=1000)


class DeploymentPromotionIn(BaseModel):
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    approval_id: str = Field(min_length=1, max_length=200)


class DeploymentRollbackIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


def create_app(
    database: str | None = None,
    *,
    api_key: str | None = None,
    allow_unauthenticated: bool = False,
    workspace_id: str = "default",
    workspace_name: str = "Default workspace",
    rate_limit_requests: int = 300,
    unauthenticated_rate_limit_requests: int = 30,
    rate_limit_window_seconds: int = 60,
    oidc_issuer: str | None = None,
    oidc_audience: str | None = None,
    oidc_jwks_url: str | None = None,
    retraining_policy_id: str | None = None,
    retraining_policy_version: str | None = None,
    retraining_policy_enabled: bool | None = None,
    retraining_min_labeled_samples: int | None = None,
    retraining_cooldown_seconds: int | None = None,
    max_request_body_bytes: int | None = None,
    training_adapters: Mapping[str, TrainingAdapter] | None = None,
    training_resource_limits: TrainingResourceLimits | None = None,
    training_workspace_root: str | None = None,
) -> FastAPI:
    """Create an API with hashed bootstrap credentials and workspace-scoped authorization."""
    if database is None:
        database = os.environ.get("MODELGUARD_DATABASE", "modelguard.db")
    expected_key = api_key or os.environ.get("MODELGUARD_API_KEY")
    retraining_policy_id = retraining_policy_id or os.environ.get(
        "MODELGUARD_RETRAINING_POLICY_ID", "deployment-managed",
    )
    retraining_policy_version = retraining_policy_version or os.environ.get(
        "MODELGUARD_RETRAINING_POLICY_VERSION", "1",
    )
    if retraining_policy_enabled is None:
        enabled_value = os.environ.get("MODELGUARD_RETRAINING_ENABLED", "false").strip().lower()
        if enabled_value not in {"true", "false"}:
            raise ValueError("MODELGUARD_RETRAINING_ENABLED must be true or false")
        retraining_policy_enabled = enabled_value == "true"
    if retraining_min_labeled_samples is None:
        retraining_min_labeled_samples = int(os.environ.get(
            "MODELGUARD_RETRAINING_MIN_LABELED_SAMPLES", "30",
        ))
    if retraining_cooldown_seconds is None:
        retraining_cooldown_seconds = int(os.environ.get(
            "MODELGUARD_RETRAINING_COOLDOWN_SECONDS", "86400",
        ))
    if type(retraining_policy_enabled) is not bool:
        raise ValueError("retraining_policy_enabled must be a boolean")
    if type(retraining_min_labeled_samples) is not int or type(retraining_cooldown_seconds) is not int:
        raise ValueError("retraining policy thresholds must be integers")
    oidc_issuer = oidc_issuer or os.environ.get("MODELGUARD_OIDC_ISSUER") or None
    oidc_audience = oidc_audience or os.environ.get("MODELGUARD_OIDC_AUDIENCE") or None
    oidc_jwks_url = oidc_jwks_url or os.environ.get("MODELGUARD_OIDC_JWKS_URL") or None
    oidc_values = (oidc_issuer, oidc_audience, oidc_jwks_url)
    if any(value is not None for value in oidc_values) and not all(oidc_values):
        raise ValueError("OIDC issuer, audience and JWKS URL must be configured together")
    oidc_verifier = (
        OIDCVerifier(issuer=oidc_issuer, audience=oidc_audience, jwks_url=oidc_jwks_url)
        if all(oidc_values) else None
    )
    if any(type(value) is not int or value < 1 for value in (
        rate_limit_requests, unauthenticated_rate_limit_requests, rate_limit_window_seconds,
    )):
        raise ValueError("rate-limit values must be positive integers")
    if expected_key is not None and (
        not isinstance(expected_key, str) or len(expected_key) < 32
    ):
        raise ValueError("bootstrap API key must contain at least 32 characters")
    if expected_key is None and not allow_unauthenticated:
        raise RuntimeError(
            "ModelGuard API authentication is not configured. Set api_key or "
            "MODELGUARD_API_KEY. For isolated tests only, explicitly set "
            "allow_unauthenticated=True."
        )
    if max_request_body_bytes is None:
        max_request_body_bytes = int(os.environ.get(
            "MODELGUARD_MAX_REQUEST_BODY_BYTES", str(1024 * 1024),
        ))
    if type(max_request_body_bytes) is not int or max_request_body_bytes < 1024:
        raise ValueError("max_request_body_bytes must be an integer of at least 1024")
    default_workspace_id = workspace_id
    database = os.environ.get("MODELGUARD_DATABASE", database)
    store = SQLiteEventStore(database)
    notification_service = NotificationService(database)
    lifecycle_database = ":memory:" if database == ":memory:" else f"{database}.lifecycle"
    lifecycle_ledger = LifecycleLedger(lifecycle_database)
    deployment_temp_root = None
    deployment_root = os.environ.get("MODELGUARD_DEPLOYMENT_ROOT")
    if not deployment_root:
        if database == ":memory:":
            deployment_temp_root = tempfile.mkdtemp(prefix="modelguard-deployments-")
            deployment_root = deployment_temp_root
        else:
            deployment_root = f"{database}.deployments"
    deployment_controller = DeploymentController(deployment_root)
    deployment_controllers = {"default": deployment_controller}
    deployment_controllers_lock = threading.RLock()

    def deployment_controller_for(workspace_id: str) -> DeploymentController:
        # Physically isolate artifacts, approvals, canaries, pointers and audit
        # databases by workspace. Hash opaque IDs before using them in filesystem paths.
        with deployment_controllers_lock:
            controller = deployment_controllers.get(workspace_id)
            if controller is None:
                workspace_digest = hashlib.sha256(workspace_id.encode("utf-8")).hexdigest()
                controller = DeploymentController(
                    os.path.join(deployment_root, "workspaces", workspace_digest)
                )
                deployment_controllers[workspace_id] = controller
            return controller
    # Lifecycle policy is deployment-owned, frozen for this app process, and never
    # accepted from an authorization request. Change its version when changing values.
    retraining_policy = RetrainingPolicy(
        policy_id=retraining_policy_id,
        version=retraining_policy_version,
        enabled=retraining_policy_enabled,
        min_labeled_samples=retraining_min_labeled_samples,
        cooldown_seconds=retraining_cooldown_seconds,
    )
    if training_adapters is None:
        adapter_factory = os.environ.get("MODELGUARD_TRAINING_ADAPTER_FACTORY")
        if adapter_factory:
            configured_adapter = load_training_adapter(adapter_factory)
            training_adapters = {configured_adapter.adapter_id: configured_adapter}
    training_orchestrator = None
    if str(getattr(store, "_database_path", database)) != ":memory:":
        training_root = training_workspace_root or os.environ.get(
            "MODELGUARD_TRAINING_WORK_ROOT",
            os.path.join(os.path.dirname(os.path.abspath(database)), "training-work"),
        )
        if training_resource_limits is None:
            training_resource_limits = TrainingResourceLimits(
                cpu_cores=int(os.environ.get("MODELGUARD_TRAINING_CPU_CORES", "1")),
                memory_mb=int(os.environ.get("MODELGUARD_TRAINING_MEMORY_MB", "2048")),
                timeout_seconds=int(os.environ.get("MODELGUARD_TRAINING_TIMEOUT_SECONDS", "1800")),
                max_attempts=int(os.environ.get("MODELGUARD_TRAINING_MAX_ATTEMPTS", "2")),
                max_artifact_bytes=int(os.environ.get("MODELGUARD_TRAINING_MAX_ARTIFACT_BYTES", str(1024 * 1024 * 1024))),
                network_access=False,
            )
        training_orchestrator = TrainingOrchestrator(
            event_store=store, lifecycle_ledger=lifecycle_ledger,
            deployment_controller_for=deployment_controller_for,
            adapters=training_adapters or {}, workspace_root=training_root,
            retraining_policy=retraining_policy, resource_limits=training_resource_limits,
        )
    store.create_workspace(workspace_id=workspace_id, name=workspace_name, created_at=_now())
    if expected_key is not None:
        store.upsert_bootstrap_credential(
            key_hash=hash_api_key(expected_key), workspace_id=workspace_id, created_at=_now(),
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if training_orchestrator is not None:
            training_orchestrator.close()
        lifecycle_ledger.close()
        notification_service.close()
        with deployment_controllers_lock:
            for controller in deployment_controllers.values():
                controller.close()
        if deployment_temp_root is not None:
            shutil.rmtree(deployment_temp_root, ignore_errors=True)
        store.close()

    app = FastAPI(title="ModelGuard API", version="0.2.0", lifespan=lifespan)
    app.add_middleware(RequestBodyLimitMiddleware, max_bytes=max_request_body_bytes)
    app.state.event_store = store
    app.state.lifecycle_ledger = lifecycle_ledger
    app.state.training_orchestrator = training_orchestrator
    app.state.notification_service = notification_service
    app.state.deployment_controller = deployment_controller
    app.state.deployment_controller_for = deployment_controller_for

    def deployment_model_key(selected_workspace: str, selected_model: str) -> str:
        workspace_digest = hashlib.sha256(selected_workspace.encode("utf-8")).hexdigest()[:16]
        model_digest = hashlib.sha256(selected_model.encode("utf-8")).hexdigest()[:24]
        return f"{workspace_digest}-{model_digest}"

    def deployment_object_key(selected_workspace: str, value: str) -> str:
        workspace_digest = hashlib.sha256(selected_workspace.encode("utf-8")).hexdigest()[:16]
        object_digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]
        return f"{workspace_digest}-{object_digest}"

    def authenticate_bearer(
        supplied: str, selected_workspace: str | None,
    ) -> dict[str, Any] | None:
        if not supplied:
            return None
        try:
            credential = store.authenticate_api_key(
                key_hash=hash_api_key(supplied), now=_now(),
                credential_id=api_key_id(supplied),
            )
        except (TypeError, ValueError):
            credential = None
        if credential is not None:
            if selected_workspace and selected_workspace != credential["workspace_id"]:
                return None
            return credential
        if oidc_verifier is None or selected_workspace is None:
            return None
        try:
            claims = oidc_verifier.verify(supplied)
        except OIDCAuthenticationError:
            return None
        membership = store.get_workspace_membership(
            issuer=claims["iss"], subject=claims["sub"], workspace_id=selected_workspace,
        )
        if membership is None:
            return None
        identity_digest = hashlib.sha256(
            (claims["iss"] + "\\0" + claims["sub"]).encode("utf-8")
        ).hexdigest()[:32]
        return {
            "credential_id": "oidc:" + identity_digest,
            "workspace_id": selected_workspace,
            "role": membership["role"],
            "is_oidc": True,
        }

    @app.middleware("http")
    async def authenticate_before_body_validation(request: Request, call_next):
        if request.url.path.startswith("/api/v1/"):
            authorization = request.headers.get("Authorization", "")
            supplied = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
            selected_workspace = request.headers.get("X-ModelGuard-Workspace")
            credential = None
            if not allow_unauthenticated:
                credential = authenticate_bearer(supplied, selected_workspace)

            if credential is not None:
                subject = f"credential:{credential['credential_id']}"
                limit = rate_limit_requests
            else:
                # Never trust X-Forwarded-For here. Configure a trusted proxy/rate
                # limiter at the edge if client-IP attribution is required.
                client_host = request.client.host if request.client else "unknown"
                subject = f"ip:{client_host}"
                limit = unauthenticated_rate_limit_requests

            subject_hash = hashlib.sha256(subject.encode("utf-8")).hexdigest()
            current_bucket = int(time.time()) // rate_limit_window_seconds
            count = store.consume_rate_limit(
                subject_hash=subject_hash,
                window_bucket=current_bucket,
                limit=limit,
            )
            if count > limit:
                retry_after = rate_limit_window_seconds - (int(time.time()) % rate_limit_window_seconds)
                return JSONResponse(
                    status_code=429,
                    content={"detail": "request rate limit exceeded"},
                    headers={"Retry-After": str(max(1, retry_after))},
                )
            if credential is None and not allow_unauthenticated:
                return JSONResponse(status_code=401, content={"detail": "invalid API credentials"})
        return await call_next(request)

    def authorize(
        authorization: str | None,
        *,
        permission: str = "workspace:read",
        model_id: str | None = None,
        workspace_id: str | None = None,
    ) -> Principal:
        if allow_unauthenticated:
            if workspace_id and workspace_id != default_workspace_id:
                raise HTTPException(status_code=401, detail="invalid workspace selection")
            principal = Principal("unsafe-local", default_workspace_id, "owner", True)
        else:
            supplied = ""
            if authorization and authorization.startswith("Bearer "):
                supplied = authorization[7:].strip()
            credential = authenticate_bearer(supplied, workspace_id)
            if credential is None:
                raise HTTPException(status_code=401, detail="invalid API credentials or workspace membership")
            principal = Principal(
                credential["credential_id"], credential["workspace_id"], credential["role"],
                credential["credential_id"] == "bootstrap",
            )
        if not principal.allows(permission):
            raise HTTPException(status_code=403, detail="insufficient permission")
        if model_id is not None and not store.model_in_workspace(
            model_id=model_id, workspace_id=principal.workspace_id,
        ):
            # Do not reveal whether a model exists in another workspace.
            raise HTTPException(status_code=404, detail="model not found")
        return principal


    @app.post("/api/v1/notifications/destinations", status_code=201)
    def create_notification_destination(payload: NotificationDestinationIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")):
        principal = authorize(authorization, workspace_id=workspace, permission="notification:admin")
        try:
            notification_service.create_destination(
                principal.workspace_id, payload.destination_id, payload.name,
                payload.endpoint_url, payload.secret, payload.enabled,
                payload.minimum_severity, payload.max_attempts, payload.backoff_seconds,
                principal.credential_id)
        except NotificationConfigurationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except sqlite3.IntegrityError as exc:
            raise HTTPException(
                status_code=409,
                detail="destination_id already exists in this workspace; use a new ID",
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        store.record_security_audit_event(workspace_id=principal.workspace_id, occurred_at=_now(),
            actor_credential_id=principal.credential_id, action="notification.destination_created",
            target_id=payload.destination_id, details={"enabled":payload.enabled})
        return {"created":True,"destination_id":payload.destination_id,"secret_stored_encrypted":True}

    @app.get("/api/v1/notifications/destinations")
    def list_notification_destinations(authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")):
        principal = authorize(authorization, workspace_id=workspace, permission="notification:read")
        return {"destinations":notification_service.list_destinations(principal.workspace_id)}

    @app.patch("/api/v1/notifications/destinations/{destination_id}")
    def update_notification_destination(destination_id: str, payload: NotificationUpdateIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")):
        principal = authorize(authorization, workspace_id=workspace, permission="notification:admin")
        try:
            changed=notification_service.update_destination(principal.workspace_id,destination_id,
                payload.enabled,payload.minimum_severity,payload.max_attempts,payload.backoff_seconds)
        except NotificationConfigurationError as exc:
            raise HTTPException(status_code=422,detail=str(exc)) from exc
        if not changed: raise HTTPException(status_code=404,detail="destination not found")
        store.record_security_audit_event(workspace_id=principal.workspace_id,occurred_at=_now(),
            actor_credential_id=principal.credential_id,action="notification.destination_updated",
            target_id=destination_id,details={"enabled":payload.enabled})
        return {"updated":True}

    @app.delete("/api/v1/notifications/destinations/{destination_id}")
    def delete_notification_destination(destination_id: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")):
        principal = authorize(authorization,workspace_id=workspace,permission="notification:admin")
        deleted=notification_service.delete_destination(principal.workspace_id,destination_id)
        if not deleted: raise HTTPException(status_code=404,detail="destination not found")
        store.record_security_audit_event(workspace_id=principal.workspace_id,occurred_at=_now(),
            actor_credential_id=principal.credential_id,action="notification.destination_deleted",
            target_id=destination_id,details={})
        return {"deleted":True}

    @app.get("/api/v1/notifications/deliveries")
    def list_notification_deliveries(limit: int=100, authorization: str | None=Header(default=None),
        workspace: str | None=Header(default=None,alias="X-ModelGuard-Workspace")):
        principal=authorize(authorization,workspace_id=workspace,permission="notification:read")
        try: return {"deliveries":notification_service.list_deliveries(principal.workspace_id,limit)}
        except ValueError as exc: raise HTTPException(status_code=422,detail=str(exc)) from exc

    @app.post("/api/v1/notifications/deliveries/{delivery_id}/retry")
    def retry_notification_delivery(delivery_id: str,authorization: str | None=Header(default=None),
        workspace: str | None=Header(default=None,alias="X-ModelGuard-Workspace")):
        principal=authorize(authorization,workspace_id=workspace,permission="notification:admin")
        if not notification_service.retry_delivery(principal.workspace_id,delivery_id):
            raise HTTPException(status_code=404,detail="failed delivery not found")
        store.record_security_audit_event(workspace_id=principal.workspace_id,occurred_at=_now(),
            actor_credential_id=principal.credential_id,action="notification.delivery_retried",
            target_id=delivery_id,details={})
        return {"retried":True}

    @app.post("/api/v1/models/{model_id}/versions/{model_version}/alerts/{alert_id}/notify")
    def enqueue_alert_notification(model_id: str,model_version: str,alert_id: str,
        authorization: str | None=Header(default=None),
        workspace: str | None=Header(default=None,alias="X-ModelGuard-Workspace")):
        principal=authorize(authorization,workspace_id=workspace,permission="notification:send",model_id=model_id)
        alert=next((x for x in store.list_alerts(model_id=model_id,model_version=model_version,limit=1000)
                    if x["alert_id"]==alert_id),None)
        if alert is None: raise HTTPException(status_code=404,detail="alert not found")
        count=notification_service.enqueue_alert(principal.workspace_id,{
            "alert_id":alert_id,"model_id":model_id,"model_version":model_version,
            "severity":alert["severity"],"created_at":alert["created_at"],
            "rationale":alert["rationale"],"status":alert["status"]})
        store.record_security_audit_event(workspace_id=principal.workspace_id,occurred_at=_now(),
            actor_credential_id=principal.credential_id,action="notification.alert_enqueued",
            target_id=alert_id,details={"deliveries_created":count})
        return {"deliveries_created":count}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict[str, str]:
        try:
            store.health_check()
            lifecycle_ledger.health_check()
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail="storage is not ready") from exc
        return {"status": "ready"}

    @app.post("/api/v1/models", status_code=201)
    def register_model(payload: ModelIn, authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")):
        principal = authorize(authorization, workspace_id=workspace, permission="model:write")
        try:
            inserted = store.register_model(
                model_id=payload.model_id, display_name=payload.display_name,
                created_at=_now(), metadata=payload.metadata,
                workspace_id=principal.workspace_id,
            )
        except RegistryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"registered": True, "inserted": inserted, "model_id": payload.model_id}

    @app.post("/api/v1/models/{model_id}/versions", status_code=201)
    def register_model_version(
        model_id: str, payload: ModelVersionIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ):
        authorize(authorization, workspace_id=workspace, permission="model:write", model_id=model_id)
        try:
            inserted = store.register_model_version(
                model_id=model_id, version=payload.version,
                created_at=_now(), metadata=payload.metadata,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RegistryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "registered": True, "inserted": inserted,
            "model_id": model_id, "version": payload.version,
        }

    @app.post("/api/v1/models/{model_id}/versions/{model_version}/feature-schemas", status_code=201)
    def register_feature_schema(
        model_id: str, model_version: str, payload: FeatureSchemaIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(
            authorization, workspace_id=workspace, permission="model:write",
            model_id=model_id,
        )
        try:
            validate_feature_schema(payload.schema_definition)
            inserted = store.register_feature_schema(
                model_id=model_id, model_version=model_version,
                schema_version=payload.schema_version,
                schema=payload.schema_definition, created_at=_now(),
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RegistryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "registered": True, "inserted": inserted, "model_id": model_id,
            "model_version": model_version, "schema_version": payload.schema_version,
        }

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/feature-schemas/{schema_version}")
    def get_feature_schema(
        model_id: str, model_version: str, schema_version: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(
            authorization, workspace_id=workspace, permission="model:read",
            model_id=model_id,
        )
        result = store.get_feature_schema(
            model_id=model_id, model_version=model_version,
            schema_version=schema_version,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="feature schema not found")
        return {
            "model_id": model_id, "model_version": model_version,
            "schema_version": schema_version, **result,
        }

    @app.post("/api/v1/models/{model_id}/evaluation-contracts", status_code=201)
    def register_evaluation_contract(
        model_id: str, payload: EvaluationContractIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="model:write",
            model_id=model_id,
        )
        try:
            result = store.register_evaluation_contract(
                workspace_id=principal.workspace_id, model_id=model_id,
                contract_id=payload.contract_id, contract=payload.contract,
                created_at=_now(), created_by=principal.credential_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RegistryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "registered": True, "inserted": result["inserted"],
            "model_id": model_id, "contract_id": result["contract_id"],
            "fingerprint": result["fingerprint"],
        }

    @app.post("/api/v1/models/{model_id}/evaluation-runs", status_code=201)
    def create_evaluation_run(
        model_id: str, payload: EvaluationRunIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="investigation:write",
            model_id=model_id,
        )
        try:
            if not store.has_model_version(model_id=model_id, version=payload.model_version):
                raise HTTPException(status_code=404, detail="model version not found")
            contract_record = store.get_evaluation_contract(
                workspace_id=principal.workspace_id, model_id=model_id,
                contract_id=payload.contract_id,
            )
            if contract_record is None:
                raise HTTPException(status_code=404, detail="registered evaluation contract not found")
            contract = contract_record["contract"]
            expected_task = (
                ("binary_classification", "accuracy")
                if payload.performance_kind == "classification"
                else ("regression", "mae")
                if payload.performance_kind == "regression"
                else None
            )
            declared_task = (contract["task"]["kind"], contract["task"]["metric"])
            if expected_task is None or declared_task != expected_task:
                raise HTTPException(status_code=422, detail="evaluation contract task does not match performance_kind")
            events = store.prediction_window(
                model_id=model_id, model_version=payload.model_version,
                start=payload.window_start, end=payload.window_end,
                labels_as_of=payload.labels_as_of,
            )
            if not events:
                raise HTTPException(status_code=422, detail="evaluation window contains no predictions")
            if any(event["contract_fingerprint"] != contract_record["fingerprint"] for event in events):
                raise HTTPException(
                    status_code=422,
                    detail="evaluation window must be fully bound to exactly the registered contract",
                )
            labeled = [event for event in events if event["label"] is not None]
            if len(labeled) < payload.minimum_sample_size:
                raise HTTPException(status_code=422, detail="insufficient labeled samples for evaluation run")
            if payload.performance_kind == "classification":
                values = [event["label"] for event in labeled] + [event["prediction"] for event in labeled]
                if any(type(value) is not int or value not in {0, 1} for value in values):
                    raise HTTPException(status_code=422, detail="classification evaluation requires binary integer labels and predictions")
                metric_name = "accuracy"
                metrics = {"accuracy": sum(
                    event["label"] == event["prediction"] for event in labeled
                ) / len(labeled)}
            else:
                pairs = [(event["label"], event["prediction"]) for event in labeled]
                if any(
                    isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
                    for pair in pairs for value in pair
                ):
                    raise HTTPException(status_code=422, detail="regression evaluation requires finite numeric labels and predictions")
                from modelguard.monitoring.performance import regression_metrics
                measured = regression_metrics(
                    [event["label"] for event in labeled],
                    [event["prediction"] for event in labeled],
                )
                metric_name = "mae"
                metrics = {"mae": measured.mae}
            snapshot = [
                {
                    "event_id": event["event_id"],
                    "prediction_id": event["prediction_id"],
                    "occurred_at": event["occurred_at"],
                    "label_revision": event["label_revision"],
                    "label_observed_at": event["label_observed_at"],
                    "prediction": event["prediction"],
                    "label": event["label"],
                    "contract_fingerprint": event["contract_fingerprint"],
                    "cohort_member_fingerprint": event["cohort_member_fingerprint"],
                }
                for event in labeled
            ]
            snapshot_json = json.dumps(
                snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False,
            )
            snapshot_fingerprint = "sha256:" + hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
            cohort_members = [event["cohort_member_fingerprint"] for event in labeled]
            cohort_fingerprint = None
            if all(member is not None for member in cohort_members):
                cohort_json = json.dumps(sorted(cohort_members), separators=(",", ":"))
                cohort_fingerprint = "sha256:" + hashlib.sha256(
                    cohort_json.encode("utf-8")
                ).hexdigest()
            scoped_model_key = deployment_model_key(principal.workspace_id, model_id)
            controller = deployment_controller_for(principal.workspace_id)
            try:
                artifact_digest = controller.artifact_digest(
                    scoped_model_key, payload.model_version,
                )
                model_artifact_sha256 = (
                    "sha256:" + artifact_digest if artifact_digest is not None else None
                )
            except DeploymentError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            attestation_key_id = None
            attestation_fingerprint = None
            evaluator_version = None
            evaluator_image_digest = None
            if payload.execution_attestation is not None:
                if model_artifact_sha256 is None:
                    raise HTTPException(
                        status_code=422,
                        detail="trusted evaluation runs require an immutable registered model artifact",
                    )
                from modelguard.attestation import verify_evaluation_attestation
                attestation = payload.execution_attestation
                signed_fields = {
                    "schema_version": 1,
                    "workspace_id": principal.workspace_id,
                    "model_id": model_id,
                    "model_version": payload.model_version,
                    "run_id": payload.run_id,
                    "contract_fingerprint": contract_record["fingerprint"],
                    "performance_kind": payload.performance_kind,
                    "window_start": payload.window_start,
                    "window_end": payload.window_end,
                    "labels_as_of": payload.labels_as_of,
                    "sample_count": len(labeled),
                    "snapshot_fingerprint": snapshot_fingerprint,
                    "cohort_fingerprint": cohort_fingerprint,
                    "model_artifact_sha256": model_artifact_sha256,
                    "evaluator_version": attestation.evaluator_version,
                    "evaluator_image_digest": attestation.evaluator_image_digest,
                }
                try:
                    attestation_fingerprint = verify_evaluation_attestation(
                        workspace_id=principal.workspace_id,
                        key_id=attestation.key_id,
                        signature=attestation.signature,
                        fields=signed_fields,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
                attestation_key_id = attestation.key_id
                evaluator_version = attestation.evaluator_version
                evaluator_image_digest = attestation.evaluator_image_digest

            inserted = store.record_evaluation_run(
                workspace_id=principal.workspace_id, run_id=payload.run_id,
                model_id=model_id, model_version=payload.model_version,
                contract_fingerprint=contract_record["fingerprint"],
                performance_kind=payload.performance_kind, metric_name=metric_name,
                window_start=payload.window_start, window_end=payload.window_end,
                labels_as_of=payload.labels_as_of, sample_count=len(labeled),
                metrics=metrics, snapshot_fingerprint=snapshot_fingerprint,
                created_at=_now(), created_by=principal.credential_id,
                cohort_fingerprint=cohort_fingerprint,
                attestation_key_id=attestation_key_id,
                attestation_fingerprint=attestation_fingerprint,
                evaluator_version=evaluator_version,
                evaluator_image_digest=evaluator_image_digest,
                model_artifact_sha256=model_artifact_sha256,
            )
        except HTTPException:
            raise
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RegistryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        run = store.get_evaluation_run(
            workspace_id=principal.workspace_id, run_id=payload.run_id,
        )
        return {
            "created": True, "inserted": inserted,
            "run": run,
        }

    @app.get("/api/v1/models")
    def list_models(authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")):
        principal = authorize(authorization, workspace_id=workspace, permission="model:read")
        return {"models": store.list_models(workspace_id=principal.workspace_id)}

    @app.post("/api/v1/predictions")
    def prediction(payload: PredictionIn, authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="ingest:write", model_id=payload.model_id)
        data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        data["workspace_id"] = principal.workspace_id
        if (payload.features is None) != (payload.schema_version is None):
            raise HTTPException(
                status_code=422,
                detail="features and schema_version must be supplied together",
            )
        if payload.schema_version is not None:
            registered = store.get_feature_schema(
                model_id=payload.model_id, model_version=payload.model_version,
                schema_version=payload.schema_version,
            )
            if registered is None:
                raise HTTPException(status_code=422, detail="feature schema is not registered")
            try:
                validate_features(payload.features, registered["schema"])
            except FeatureSchemaValidationError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            inserted = store.record_prediction(**data)
        except EventConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"accepted": True, "inserted": inserted, "prediction_id": payload.prediction_id}

    @app.post("/api/v1/labels")
    def label(payload: LabelIn, authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="ingest:write", model_id=payload.model_id)
        data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        try:
            inserted = store.attach_label(**data)
        except EventConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"accepted": True, "inserted": inserted}

    @app.get("/api/v1/models/{model_id}/predictions/{prediction_id}/label")
    def latest_label(model_id: str, prediction_id: str,
                     authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        result = store.latest_label(model_id=model_id, prediction_id=prediction_id)
        if result is None:
            raise HTTPException(status_code=404, detail="label not found")
        return result

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/monitoring/performance")
    def monitoring_performance(
        model_id: str,
        model_version: str,
        start: str,
        end: str,
        labels_as_of: str,
        min_samples: int = 30,
        positive_label: int = 1,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Evaluate a closed prediction window using only labels known by labels_as_of."""
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if not 1 <= min_samples <= 10000:
            raise HTTPException(status_code=422, detail="min_samples must be between 1 and 10000")
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        try:
            events = store.prediction_window(
                model_id=model_id, model_version=model_version,
                start=start, end=end, labels_as_of=labels_as_of,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        labeled = [event for event in events if event["label"] is not None]
        result: dict[str, Any] = {
            "model_id": model_id,
            "model_version": model_version,
            "window": {"start": start, "end_exclusive": end, "labels_as_of": labels_as_of},
            "prediction_count": len(events),
            "labeled_count": len(labeled),
            "unlabeled_count": len(events) - len(labeled),
            "minimum_labeled_samples": min_samples,
            "status": "insufficient_evidence",
            "reason": None,
            "metrics": None,
        }
        if len(labeled) < min_samples:
            result["reason"] = "not_enough_labels_available_as_of_evaluation_time"
            return result
        from modelguard.monitoring.performance import classification_metrics
        y_true = [event["label"] for event in labeled]
        y_pred = [event["prediction"] for event in labeled]
        # This endpoint is explicitly binary. Do not silently collapse
        # multiclass labels into the negative class or accept JSON containers.
        values = y_true + y_pred
        if any(type(value) is not int for value in values) or len(set(values)) > 2:
            result["reason"] = "incompatible_or_invalid_binary_classification_labels"
            return result
        try:
            metrics = classification_metrics(
                y_true, y_pred, positive_label=positive_label,
            )
        except (TypeError, ValueError):
            result["reason"] = "incompatible_or_invalid_classification_labels"
            return result
        result["status"] = "measured"
        result["metrics"] = {
            "count": metrics.count,
            "accuracy": metrics.accuracy,
            "precision": metrics.precision,
            "recall": metrics.recall,
            "f1": metrics.f1,
            "true_positive": metrics.true_positive,
            "false_positive": metrics.false_positive,
            "true_negative": metrics.true_negative,
            "false_negative": metrics.false_negative,
        }
        return result

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/monitoring/compare")
    def monitoring_compare(
        model_id: str,
        model_version: str,
        baseline_start: str,
        baseline_end: str,
        current_start: str,
        current_end: str,
        labels_as_of: str,
        performance_kind: str = "classification",
        min_samples: int = 30,
        confidence: float = 0.95,
        tolerance: float = 0.05,
        resamples: int = 2000,
        baseline_run_id: str | None = None,
        current_run_id: str | None = None,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Compare two historical windows without treating drift or uncertainty as health."""
        principal = authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if performance_kind not in {"classification", "regression"}:
            raise HTTPException(status_code=422, detail="performance_kind must be classification or regression")
        if not 2 <= min_samples <= 10000:
            raise HTTPException(status_code=422, detail="min_samples must be between 2 and 10000")
        try:
            parsed = [
                datetime.fromisoformat(value.replace("Z", "+00:00"))
                for value in (baseline_start, baseline_end, current_start, current_end)
            ]
            if any(value.tzinfo is None or value.utcoffset() is None for value in parsed):
                raise ValueError("comparison window timestamps must be timezone-aware")
            baseline_start_dt, baseline_end_dt, current_start_dt, current_end_dt = (
                value.astimezone(timezone.utc) for value in parsed
            )
            if not (
                baseline_start_dt < baseline_end_dt
                and baseline_end_dt <= current_start_dt
                and current_start_dt < current_end_dt
            ):
                raise ValueError("baseline and current windows must be ordered and non-overlapping")
            windows = store.comparison_windows(
                model_id=model_id, model_version=model_version,
                baseline_start=baseline_start, baseline_end=baseline_end,
                current_start=current_start, current_end=current_end,
                labels_as_of=labels_as_of,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        if (baseline_run_id is None) != (current_run_id is None):
            raise HTTPException(
                status_code=422,
                detail="baseline_run_id and current_run_id must be supplied together",
            )
        if any(
            value is not None and (not value.strip() or len(value) > 200)
            for value in (baseline_run_id, current_run_id)
        ):
            raise HTTPException(status_code=422, detail="invalid evaluation run ID")

        baseline_events = windows["baseline"]
        current_events = windows["current"]
        contract_comparability = assess_window_contract_comparability(
            baseline_events, current_events,
        )
        baseline_labeled = [event for event in baseline_events if event["label"] is not None]
        current_labeled = [event for event in current_events if event["label"] is not None]
        response: dict[str, Any] = {
            "model_id": model_id,
            "model_version": model_version,
            "performance_kind": performance_kind,
            "windows": {
                "baseline": {
                    "start": baseline_start, "end_exclusive": baseline_end,
                    "prediction_count": len(baseline_events),
                    "labeled_count": len(baseline_labeled),
                    "unlabeled_count": len(baseline_events) - len(baseline_labeled),
                },
                "current": {
                    "start": current_start, "end_exclusive": current_end,
                    "prediction_count": len(current_events),
                    "labeled_count": len(current_labeled),
                    "unlabeled_count": len(current_events) - len(current_labeled),
                },
                "labels_as_of": labels_as_of,
            },
            "minimum_labeled_samples_per_window": min_samples,
            "confidence": confidence,
            "tolerance": tolerance,
            "status": "insufficient_evidence",
            "reason": None,
            "population_comparability": contract_comparability["status"],
            "contract_comparability": contract_comparability,
            "degradation_supported": None,
            "interpretation": "population_comparability_not_established",
            "comparison": None,
        }
        if contract_comparability["status"] == "insufficient_evidence":
            response["reason"] = contract_comparability["reason"]
            return response
        if contract_comparability["status"] == "incomparable":
            response["status"] = "incomparable"
            response["reason"] = contract_comparability["reason"]
            response["interpretation"] = "windows_not_comparable_under_declared_evaluation_contracts"
            return response
        if contract_comparability["status"] == "declared_contract_match_execution_unverified":
            contract_record = store.get_evaluation_contract_by_fingerprint(
                workspace_id=principal.workspace_id, model_id=model_id,
                fingerprint=contract_comparability["baseline"]["fingerprints"][0],
            )
            if contract_record is None:
                contract_comparability["status"] = "insufficient_evidence"
                contract_comparability["reason"] = "registered_contract_metadata_unavailable"
            else:
                declared_task = contract_record["contract"]["task"]
                expected_task = (
                    {"kind": "binary_classification", "metric": "accuracy"}
                    if performance_kind == "classification"
                    else {"kind": "regression", "metric": "mae"}
                )
                contract_comparability["declared_task"] = {
                    "kind": declared_task["kind"], "metric": declared_task["metric"],
                }
                if any(declared_task[key] != value for key, value in expected_task.items()):
                    contract_comparability["status"] = "incomparable"
                    contract_comparability["reason"] = "evaluation_contract_task_does_not_match_requested_performance_kind"
        attested_runs = None
        if baseline_run_id is not None and current_run_id is not None:
            baseline_run = store.get_evaluation_run(
                workspace_id=principal.workspace_id, run_id=baseline_run_id,
            )
            current_run = store.get_evaluation_run(
                workspace_id=principal.workspace_id, run_id=current_run_id,
            )
            if baseline_run is None or current_run is None:
                raise HTTPException(status_code=404, detail="historical evaluation run not found in workspace")
            if contract_comparability["status"] != "declared_contract_match_execution_unverified":
                response["reason"] = contract_comparability["reason"]
                response["population_comparability"] = contract_comparability["status"]
                if contract_comparability["status"] == "incomparable":
                    response["status"] = "incomparable"
                    response["interpretation"] = "windows_not_comparable_under_declared_evaluation_contracts"
                return response

            def same_utc_timestamp(actual: str, expected: str) -> bool:
                parsed_actual = datetime.fromisoformat(actual.replace("Z", "+00:00"))
                parsed_expected = datetime.fromisoformat(expected.replace("Z", "+00:00"))
                return (
                    parsed_actual.tzinfo is not None and parsed_actual.utcoffset() is not None
                    and parsed_expected.tzinfo is not None and parsed_expected.utcoffset() is not None
                    and parsed_actual.astimezone(timezone.utc) == parsed_expected.astimezone(timezone.utc)
                )

            run_window_match = (
                baseline_run["model_id"] == model_id
                and current_run["model_id"] == model_id
                and baseline_run["model_version"] == model_version
                and current_run["model_version"] == model_version
                and baseline_run["performance_kind"] == performance_kind
                and current_run["performance_kind"] == performance_kind
                and baseline_run["metric_name"] == ("accuracy" if performance_kind == "classification" else "mae")
                and current_run["metric_name"] == ("accuracy" if performance_kind == "classification" else "mae")
                and same_utc_timestamp(baseline_run["window_start"], baseline_start)
                and same_utc_timestamp(baseline_run["window_end"], baseline_end)
                and same_utc_timestamp(current_run["window_start"], current_start)
                and same_utc_timestamp(current_run["window_end"], current_end)
                and same_utc_timestamp(baseline_run["labels_as_of"], labels_as_of)
                and same_utc_timestamp(current_run["labels_as_of"], labels_as_of)
                and baseline_run["sample_count"] == len(baseline_labeled)
                and current_run["sample_count"] == len(current_labeled)
                and baseline_run["contract_fingerprint"] == contract_comparability["baseline"]["fingerprints"][0]
                and current_run["contract_fingerprint"] == contract_comparability["current"]["fingerprints"][0]
            )
            if not run_window_match:
                contract_comparability["status"] = "incomparable"
                contract_comparability["reason"] = "attested_runs_do_not_match_requested_model_windows_or_contracts"
            elif not all(
                run["execution_attestation_verified"] is True
                and run["cohort_identity_verified"] is True
                and run["model_artifact_sha256"] is not None
                for run in (baseline_run, current_run)
            ):
                contract_comparability["status"] = "insufficient_evidence"
                contract_comparability["reason"] = "trusted_execution_cohort_and_artifact_attestations_required"
            elif any(
                baseline_run[field] != current_run[field]
                for field in (
                    "cohort_fingerprint", "model_artifact_sha256",
                    "attestation_key_id", "evaluator_version", "evaluator_image_digest",
                )
            ):
                contract_comparability["status"] = "incomparable"
                contract_comparability["reason"] = "attested_population_artifact_or_evaluator_identity_differs"
            else:
                contract_comparability["status"] = "attested_contract_and_population_match"
                contract_comparability["reason"] = None
                contract_comparability["execution_verified"] = True
                contract_comparability["cohort_fingerprint"] = baseline_run["cohort_fingerprint"]
                contract_comparability["model_artifact_sha256"] = baseline_run["model_artifact_sha256"]
                attested_runs = {
                    "baseline_run_id": baseline_run_id,
                    "current_run_id": current_run_id,
                    "attestation_key_id": baseline_run["attestation_key_id"],
                    "evaluator_version": baseline_run["evaluator_version"],
                    "evaluator_image_digest": baseline_run["evaluator_image_digest"],
                }

        response["population_comparability"] = contract_comparability["status"]
        if attested_runs is not None:
            response["attested_evaluation_runs"] = attested_runs
        if contract_comparability["status"] == "insufficient_evidence":
            response["reason"] = contract_comparability["reason"]
            return response
        if contract_comparability["status"] == "incomparable":
            response["status"] = "incomparable"
            response["reason"] = contract_comparability["reason"]
            response["interpretation"] = "windows_not_comparable_under_declared_evaluation_contracts"
            return response
        if len(baseline_labeled) < min_samples or len(current_labeled) < min_samples:
            response["reason"] = "not_enough_labels_in_both_windows_as_of_evaluation_time"
            return response

        from modelguard.monitoring.comparison import compare_accuracy, compare_mae
        try:
            if performance_kind == "classification":
                observations = [
                    event["label"] for event in baseline_labeled + current_labeled
                ] + [
                    event["prediction"] for event in baseline_labeled + current_labeled
                ]
                if any(type(value) is not int or value not in {0, 1} for value in observations):
                    response["reason"] = "incompatible_or_invalid_binary_classification_evidence"
                    return response
                comparison = compare_accuracy(
                    sum(event["prediction"] == event["label"] for event in baseline_labeled),
                    len(baseline_labeled),
                    sum(event["prediction"] == event["label"] for event in current_labeled),
                    len(current_labeled),
                    confidence=confidence,
                )
                metric_name = "accuracy"
            else:
                pairs = [
                    (event["label"], event["prediction"])
                    for event in baseline_labeled + current_labeled
                ]
                if any(
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    or not isfinite(value)
                    for pair in pairs for value in pair
                ):
                    response["reason"] = "invalid_or_nonfinite_regression_evidence"
                    return response
                comparison = compare_mae(
                    [abs(float(event["prediction"]) - float(event["label"])) for event in baseline_labeled],
                    [abs(float(event["prediction"]) - float(event["label"])) for event in current_labeled],
                    confidence=confidence, resamples=resamples,
                )
                metric_name = "mae"
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail=f"invalid comparison parameters or evidence: {exc}") from exc

        response["status"] = "measured"
        response["comparison"] = {
            "metric": metric_name,
            "baseline_value": comparison.baseline_value,
            "current_value": comparison.current_value,
            "difference_current_minus_baseline": comparison.difference,
            "lower": comparison.lower,
            "upper": comparison.upper,
            "confidence": comparison.confidence,
            "method": comparison.method,
            "practical_regression_tolerance": tolerance,
        }
        if attested_runs is None:
            # Declared fingerprints alone are not execution or population attestation.
            response["degradation_supported"] = None
            response["interpretation"] = "descriptive_metric_difference_only_execution_provenance_unverified"
        else:
            if performance_kind == "classification":
                degradation_supported = comparison.upper < -tolerance
                improvement_supported = comparison.lower > tolerance
            else:
                degradation_supported = comparison.lower > tolerance
                improvement_supported = comparison.upper < -tolerance
            response["degradation_supported"] = degradation_supported
            response["improvement_supported"] = improvement_supported
            response["interpretation"] = (
                "attested_historical_degradation_supported"
                if degradation_supported
                else "attested_historical_comparison_no_supported_degradation"
            )
        return response

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/monitoring/regression")
    def monitoring_regression(
        model_id: str, model_version: str, start: str, end: str,
        labels_as_of: str, min_samples: int = 30,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Evaluate numeric regression predictions using delayed labels."""
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if not 1 <= min_samples <= 10000:
            raise HTTPException(status_code=422, detail="min_samples must be between 1 and 10000")
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        try:
            events = store.prediction_window(
                model_id=model_id, model_version=model_version,
                start=start, end=end, labels_as_of=labels_as_of,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        labeled = [event for event in events if event["label"] is not None]
        response: dict[str, Any] = {
            "model_id": model_id, "model_version": model_version,
            "window": {"start": start, "end_exclusive": end, "labels_as_of": labels_as_of},
            "prediction_count": len(events), "labeled_count": len(labeled),
            "unlabeled_count": len(events) - len(labeled),
            "minimum_labeled_samples": min_samples,
            "status": "insufficient_evidence", "reason": None, "metrics": None,
        }
        if len(labeled) < min_samples:
            response["reason"] = "not_enough_labels_available_as_of_evaluation_time"
            return response
        pairs = [(event["label"], event["prediction"]) for event in labeled]
        if any(
            isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
            for pair in pairs for value in pair
        ):
            response["reason"] = "regression_values_must_be_finite_numbers"
            return response
        from modelguard.monitoring.performance import regression_metrics
        try:
            metrics = regression_metrics(
                [float(pair[0]) for pair in pairs],
                [float(pair[1]) for pair in pairs],
            )
        except (TypeError, ValueError, OverflowError):
            response["reason"] = "invalid_regression_evidence"
            return response
        response["status"] = "measured"
        response["metrics"] = {
            "count": metrics.count, "mae": metrics.mae,
            "mse": metrics.mse, "rmse": metrics.rmse,
        }
        return response

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/monitoring/confidence")
    def monitoring_confidence(
        model_id: str, model_version: str, start: str, end: str,
        labels_as_of: str, min_samples: int = 30, bins: int = 10,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Measure predicted-class confidence reliability against observed correctness."""
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if not 1 <= min_samples <= 10000:
            raise HTTPException(status_code=422, detail="min_samples must be between 1 and 10000")
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        try:
            events = store.prediction_window(
                model_id=model_id, model_version=model_version,
                start=start, end=end, labels_as_of=labels_as_of,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        labeled = [event for event in events if event["label"] is not None]
        response: dict[str, Any] = {
            "model_id": model_id, "model_version": model_version,
            "window": {"start": start, "end_exclusive": end, "labels_as_of": labels_as_of},
            "prediction_count": len(events), "labeled_count": len(labeled),
            "unlabeled_count": len(events) - len(labeled),
            "minimum_labeled_samples": min_samples,
            "status": "insufficient_evidence", "reason": None, "metrics": None,
            "interpretation": "predicted-class confidence reliability; not positive-class probability calibration",
        }
        if len(labeled) < min_samples:
            response["reason"] = "not_enough_labels_available_as_of_evaluation_time"
            return response
        if any(event["confidence"] is None for event in labeled):
            response["reason"] = "confidence_missing_for_one_or_more_labeled_predictions"
            return response
        try:
            metrics = confidence_reliability(
                [event["confidence"] for event in labeled],
                [event["prediction"] == event["label"] for event in labeled],
                bins=bins,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        response["status"] = "measured"
        response["metrics"] = metrics
        return response

    @app.post("/api/v1/models/{model_id}/versions/{model_version}/reference-profiles", status_code=201)
    def create_reference_profile(
        model_id: str, model_version: str, payload: ReferenceProfileIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Store aggregate feature histograms; raw feature rows are not accepted."""
        authorize(authorization, workspace_id=workspace, permission="model:write", model_id=model_id)
        if not payload.features or len(payload.features) > 500:
            raise HTTPException(status_code=422, detail="features must contain between 1 and 500 aggregate feature profiles")
        for name, feature in payload.features.items():
            if not isinstance(name, str) or not name or len(name) > 200:
                raise HTTPException(status_code=422, detail="feature names must be non-empty strings of at most 200 characters")
            if not isinstance(feature, dict) or feature.get("kind") not in {"numeric", "categorical"}:
                raise HTTPException(status_code=422, detail=f"feature {name!r} must define numeric or categorical counts")
            counts = feature.get("counts")
            if not isinstance(counts, list) or not counts or len(counts) > 1000 or any(type(value) is not int or value < 0 for value in counts):
                raise HTTPException(status_code=422, detail=f"feature {name!r} counts must be non-negative integers")
            if sum(counts) == 0:
                raise HTTPException(status_code=422, detail=f"feature {name!r} must contain observations")
            if feature["kind"] == "numeric":
                edges = feature.get("edges")
                if not isinstance(edges, list) or len(edges) != len(counts) + 1:
                    raise HTTPException(status_code=422, detail=f"numeric feature {name!r} requires len(edges) = len(counts) + 1")
                if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) for value in edges):
                    raise HTTPException(status_code=422, detail=f"numeric feature {name!r} edges must be finite numbers")
                if any(left >= right for left, right in zip(edges, edges[1:])):
                    raise HTTPException(status_code=422, detail=f"numeric feature {name!r} edges must be strictly increasing")
            else:
                categories = feature.get("categories")
                if (
                    not isinstance(categories, list)
                    or len(categories) != len(counts)
                    or any(not isinstance(value, str) for value in categories)
                    or len(set(categories)) != len(categories)
                ):
                    raise HTTPException(status_code=422, detail=f"categorical feature {name!r} categories must be unique strings aligned with counts")
        try:
            inserted = store.save_reference_profile(
                model_id=model_id, model_version=model_version,
                profile_id=payload.profile_id, created_at=_now(), features=payload.features,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"stored": True, "inserted": inserted, "profile_id": payload.profile_id}

    @app.post("/api/v1/models/{model_id}/versions/{model_version}/monitoring/drift")
    def monitoring_drift(
        model_id: str, model_version: str, payload: DriftCompareIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Compare current aggregate feature counts with a versioned reference profile."""
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        profile = store.get_reference_profile(
            model_id=model_id, model_version=model_version, profile_id=payload.profile_id,
        )
        if profile is None:
            raise HTTPException(status_code=404, detail="reference profile not found")
        try:
            result = compare_aggregate_profiles(
                profile["features"], payload.current_features,
                min_samples=payload.min_samples,
                warning_psi=payload.warning_psi,
                critical_psi=payload.critical_psi,
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail=f"invalid aggregate drift evidence: {exc}") from exc
        return {
            "model_id": model_id, "model_version": model_version,
            "reference_profile_id": payload.profile_id,
            "status": result["status"], "thresholds": {
                "warning_psi": payload.warning_psi, "critical_psi": payload.critical_psi,
                "minimum_samples_per_distribution": payload.min_samples,
            },
            "features": result["features"],
            "interpretation": "distribution shift is a monitoring signal, not proof of model-quality degradation",
        }

    @app.post("/api/v1/operational-events", status_code=201)
    def operational_event(
        payload: OperationalEventIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="ingest:write", model_id=payload.model_id)
        data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        try:
            inserted = store.record_operational_event(**data)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"accepted": True, "inserted": inserted, "event_id": payload.event_id}

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/monitoring/operations")
    def monitoring_operations(
        model_id: str, model_version: str, start: str, end: str,
        min_events: int = 1, failure_rate_threshold: float = 0.05,
        max_p95_latency_ms: float | None = None,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if not 1 <= min_events <= 100000:
            raise HTTPException(status_code=422, detail="min_events must be between 1 and 100000")
        if not 0 <= failure_rate_threshold <= 1:
            raise HTTPException(status_code=422, detail="failure_rate_threshold must be between 0 and 1")
        if max_p95_latency_ms is not None and (not isfinite(max_p95_latency_ms) or max_p95_latency_ms < 0):
            raise HTTPException(status_code=422, detail="max_p95_latency_ms must be finite and non-negative")
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        try:
            events = store.operational_window(
                model_id=model_id, model_version=model_version, start=start, end=end,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        count = len(events)
        failed = sum(event["status"] == "failed" for event in events)
        degraded = sum(event["status"] == "degraded" for event in events)
        latencies = sorted(event["latency_ms"] for event in events if event["latency_ms"] is not None)
        p95 = latencies[max(0, int(0.95 * len(latencies) + 0.999999) - 1)] if latencies else None
        if count < min_events:
            status = "insufficient_evidence"
        elif failed / count > failure_rate_threshold or (
            max_p95_latency_ms is not None and p95 is not None and p95 > max_p95_latency_ms
        ):
            status = "failed"
        elif degraded or failed:
            status = "degraded"
        else:
            status = "healthy"
        return {
            "model_id": model_id, "model_version": model_version,
            "window": {"start": start, "end_exclusive": end},
            "event_count": count, "failed_count": failed, "degraded_count": degraded,
            "failure_rate": failed / count if count else None,
            "latency_sample_count": len(latencies), "p95_latency_ms": p95,
            "status": status,
            "thresholds": {"minimum_events": min_events, "failure_rate": failure_rate_threshold,
                           "max_p95_latency_ms": max_p95_latency_ms},
        }

    @app.post(
        "/api/v1/models/{model_id}/versions/{model_version}/investigation-policies",
        status_code=201,
    )
    def create_investigation_policy(
        model_id: str, model_version: str, payload: InvestigationPolicyIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="investigation:write", model_id=model_id)
        policy = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        policy.pop("policy_id")
        policy.pop("policy_version")
        numeric_values = [
            value for value in policy.values()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        ]
        if any(not isfinite(value) for value in numeric_values):
            raise HTTPException(status_code=422, detail="policy thresholds must be finite")
        if policy["drift_critical_psi"] < policy["drift_warning_psi"]:
            raise HTTPException(status_code=422, detail="drift_critical_psi must be >= drift_warning_psi")
        if policy["failure_rate_critical"] < policy["failure_rate_warning"]:
            raise HTTPException(status_code=422, detail="failure_rate_critical must be >= failure_rate_warning")
        if policy["classification_min_accuracy"] is None and policy["regression_max_mae"] is None:
            raise HTTPException(status_code=422, detail="at least one task-specific performance threshold is required")
        try:
            inserted = store.save_investigation_policy(
                model_id=model_id, model_version=model_version,
                policy_id=payload.policy_id, policy_version=payload.policy_version,
                created_at=_now(), policy=policy,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if inserted:
            store.record_audit_event(
                occurred_at=_now(),
                actor=principal.credential_id,
                action="investigation_policy.created",
                model_id=model_id, model_version=model_version,
                entity_type="investigation_policy",
                entity_id=f"{payload.policy_id}:{payload.policy_version}",
                details={"policy": policy, "credential_id": principal.credential_id},
            )
        return {
            "created": True, "inserted": inserted,
            "policy_id": payload.policy_id, "policy_version": payload.policy_version,
            "policy": policy,
        }

    @app.get(
        "/api/v1/models/{model_id}/versions/{model_version}/investigation-policies/{policy_id}/{policy_version}"
    )
    def get_investigation_policy(
        model_id: str, model_version: str, policy_id: str, policy_version: str,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        result = store.get_investigation_policy(
            model_id=model_id, model_version=model_version,
            policy_id=policy_id, policy_version=policy_version,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="investigation policy version not found")
        return {
            "model_id": model_id, "model_version": model_version,
            "policy_id": policy_id, "policy_version": policy_version, **result,
        }

    @app.post("/api/v1/investigations/evaluate", status_code=201)
    def evaluate_investigation(
        payload: EvidenceInvestigationIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Recompute an investigation from one consistent persisted-data snapshot."""
        principal = authorize(authorization, workspace_id=workspace, permission="investigation:write", model_id=payload.model_id)
        if payload.performance_kind not in {"classification", "regression"}:
            raise HTTPException(status_code=422, detail="performance_kind must be classification or regression")
        try:
            inputs = store.investigation_inputs(
                model_id=payload.model_id, model_version=payload.model_version,
                policy_id=payload.policy_id, policy_version=payload.policy_version,
                profile_id=payload.profile_id, start=payload.window_start,
                end=payload.window_end, labels_as_of=payload.labels_as_of,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        contract_record = store.get_evaluation_contract(
            workspace_id=principal.workspace_id, model_id=payload.model_id,
            contract_id=payload.contract_id,
        )
        if contract_record is None:
            raise HTTPException(status_code=404, detail="registered evaluation contract not found")
        expected_task = (
            ("binary_classification", "accuracy")
            if payload.performance_kind == "classification"
            else ("regression", "mae")
        )
        contract = contract_record["contract"]
        if (contract["task"]["kind"], contract["task"]["metric"]) != expected_task:
            raise HTTPException(
                status_code=422,
                detail="evaluation contract task does not match performance_kind",
            )

        policy = inputs["policy"]["policy"]
        predictions = inputs["predictions"]
        labeled = [event for event in predictions if event["label"] is not None]
        bound_count = sum(
            event["contract_fingerprint"] == contract_record["fingerprint"]
            for event in predictions
        )
        contract_bound = bool(predictions) and bound_count == len(predictions)
        performance: dict[str, Any] = {
            "status": "insufficient_evidence",
            "prediction_count": len(predictions),
            "labeled_count": len(labeled),
            "minimum_labeled_samples": policy["min_labeled_samples"],
            "contract_bound": contract_bound,
            "metrics": None,
            "reason": None,
        }
        performance_state = "insufficient_evidence"
        if not contract_bound:
            performance["reason"] = "evaluation_contract_coverage_missing_or_mixed"
        elif len(labeled) < policy["min_labeled_samples"]:
            performance["reason"] = "not_enough_labels_available_as_of_evaluation_time"
        elif payload.performance_kind == "classification":
            values = [event["label"] for event in labeled] + [event["prediction"] for event in labeled]
            if (
                any(type(value) is not int or value not in {0, 1} for value in values)
                or policy["classification_min_accuracy"] is None
            ):
                performance["reason"] = "binary_classification_evidence_or_policy_threshold_missing"
            else:
                from modelguard.monitoring.performance import classification_metrics
                metrics = classification_metrics(
                    [event["label"] for event in labeled],
                    [event["prediction"] for event in labeled],
                )
                performance["metrics"] = {
                    "count": metrics.count, "accuracy": metrics.accuracy,
                    "precision": metrics.precision, "recall": metrics.recall, "f1": metrics.f1,
                }
                performance["threshold"] = {"minimum_accuracy": policy["classification_min_accuracy"]}
                performance_state = (
                    "degraded" if metrics.accuracy < policy["classification_min_accuracy"]
                    else "healthy"
                )
                performance["status"] = "measured"
        else:
            pairs = [(event["label"], event["prediction"]) for event in labeled]
            if (
                policy["regression_max_mae"] is None
                or any(
                    isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value)
                    for pair in pairs for value in pair
                )
            ):
                performance["reason"] = "finite_regression_evidence_or_policy_threshold_missing"
            else:
                from modelguard.monitoring.performance import regression_metrics
                try:
                    metrics = regression_metrics(
                        [float(pair[0]) for pair in pairs],
                        [float(pair[1]) for pair in pairs],
                    )
                except (TypeError, ValueError, OverflowError):
                    performance["reason"] = "invalid_regression_evidence"
                else:
                    performance["metrics"] = {
                        "count": metrics.count, "mae": metrics.mae,
                        "mse": metrics.mse, "rmse": metrics.rmse,
                    }
                    performance["threshold"] = {"maximum_mae": policy["regression_max_mae"]}
                    performance_state = (
                        "degraded" if metrics.mae > policy["regression_max_mae"]
                        else "healthy"
                    )
                    performance["status"] = "measured"

        try:
            drift = compare_aggregate_profiles(
                inputs["profile"]["features"], payload.current_features,
                min_samples=policy["min_drift_samples"],
                warning_psi=policy["drift_warning_psi"],
                critical_psi=policy["drift_critical_psi"],
            )
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(status_code=422, detail=f"invalid aggregate drift evidence: {exc}") from exc
        feature_drift_states = [
            feature["status"] for feature in drift["features"].values()
        ]
        if any(state in {"drift_detected", "high_shift"} for state in feature_drift_states):
            drift_state = "drift_detected"
        elif all(state == "within_threshold" for state in feature_drift_states):
            drift_state = "within_threshold"
        else:
            # A mixture of stable and under-sampled features is not itself drift.
            drift_state = "insufficient_evidence"

        operational_events = inputs["operations"]
        operational_count = len(operational_events)
        failed_count = sum(event["status"] == "failed" for event in operational_events)
        degraded_count = sum(event["status"] == "degraded" for event in operational_events)
        latencies = sorted(
            event["latency_ms"] for event in operational_events
            if event["latency_ms"] is not None
        )
        p95 = latencies[ceil(0.95 * len(latencies)) - 1] if latencies else None
        operations: dict[str, Any] = {
            "event_count": operational_count,
            "minimum_events": policy["min_operational_events"],
            "failed_count": failed_count, "degraded_count": degraded_count,
            "failure_rate": failed_count / operational_count if operational_count else None,
            "latency_sample_count": len(latencies), "p95_latency_ms": p95,
            "status": "insufficient_evidence",
        }
        operations_state = "insufficient_evidence"
        latency_sufficient = policy["max_p95_latency_ms"] is None or p95 is not None
        if operational_count >= policy["min_operational_events"] and latency_sufficient:
            failure_rate = failed_count / operational_count
            if (
                failure_rate > policy["failure_rate_critical"]
                or (
                    policy["max_p95_latency_ms"] is not None
                    and p95 is not None and p95 > policy["max_p95_latency_ms"]
                )
            ):
                operations_state = "failed"
            elif failure_rate > policy["failure_rate_warning"] or degraded_count or failed_count:
                operations_state = "degraded"
            else:
                operations_state = "healthy"
            operations["status"] = (
                "degraded" if operations_state == "degraded"
                else "failed" if operations_state == "failed" else "healthy"
            )
        elif not latency_sufficient:
            operations["reason"] = "latency_threshold_configured_but_no_latency_samples_available"
        else:
            operations["reason"] = "not_enough_operational_events"

        correlated = correlate_evidence({
            "performance": performance_state,
            "drift": drift_state,
            "operations": (
                "failed" if operations_state == "failed"
                else "degraded" if operations_state == "degraded"
                else operations_state
            ),
        })
        evidence = {
            "provenance": "server_recomputed_from_persisted_event_store_snapshot",
            "policy": {
                "policy_id": payload.policy_id,
                "policy_version": payload.policy_version,
                "created_at": inputs["policy"]["created_at"],
                "thresholds": policy,
            },
            "window": {
                "start": payload.window_start, "end_exclusive": payload.window_end,
                "labels_as_of": payload.labels_as_of,
            },
            "evaluation_contract": {
                "contract_id": payload.contract_id,
                "fingerprint": contract_record["fingerprint"],
                "status": "bound" if contract_bound else "coverage_missing_or_mixed",
                "contract_execution_verified": False,
            },
            "performance": {**performance, "decision_state": performance_state},
            "drift": drift,
            "operations": operations,
            "signals": correlated["signals"],
            "decision": {
                "status": correlated["status"], "rationale": correlated["rationale"],
                "confidence": "not_statistically_calibrated",
                "limitations": [
                    "Aggregate drift is a distribution-shift signal, not proof of model degradation.",
                    "Performance decisions use the explicit task-specific threshold in the selected immutable policy.",
                    "Evaluation contract binding is declared by the ingestion client; preprocessing execution is not cryptographically verified.",
                    "Operational health reflects submitted telemetry, not independently probed infrastructure.",
                    "This evaluation does not authorize retraining, validation, promotion or deployment.",
                ],
            },
        }
        try:
            inserted, queued = store.record_investigation_bundle(
                investigation_id=payload.investigation_id,
                model_id=payload.model_id, model_version=payload.model_version,
                created_at=_now(), window_start=payload.window_start,
                window_end=payload.window_end, status=correlated["status"],
                rationale=correlated["rationale"], evidence=evidence,
                workspace_id=principal.workspace_id, actor=principal.credential_id,
                audit_action="investigation.evaluated",
                audit_details={
                    "status": correlated["status"],
                    "policy_id": payload.policy_id,
                    "policy_version": payload.policy_version,
                    "provenance": evidence["provenance"],
                },
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "created": True, "inserted": inserted,
            "investigation_id": payload.investigation_id,
            "status": correlated["status"], "rationale": correlated["rationale"],
            "evidence": evidence, "notification_deliveries_queued": queued,
        }

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/audit")
    def list_audit_events(
        model_id: str, model_version: str, limit: int = 100,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="audit:read", model_id=model_id)
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        if not 1 <= limit <= 1000:
            raise HTTPException(status_code=422, detail="limit must be between 1 and 1000")
        return {"events": store.list_audit_events(
            model_id=model_id, model_version=model_version, limit=limit,
        )}

    @app.get("/api/v1/audit/verify")
    def verify_audit_chain(authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="audit:read")
        return store.verify_audit_chain()

    @app.post("/api/v1/investigations", status_code=201)
    def create_investigation(
        payload: InvestigationIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        """Persist a traceable snapshot of supplied signal states and evidence references."""
        principal = authorize(authorization, workspace_id=workspace, permission="investigation:write", model_id=payload.model_id)
        if any(
            not isinstance(reference, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,200}", reference)
            for reference in payload.evidence_refs
        ):
            raise HTTPException(status_code=422, detail="evidence_refs must be opaque identifiers, not free text")
        correlated = correlate_evidence(payload.signals)
        evidence = {
            "signals": correlated["signals"],
            "evidence_refs": payload.evidence_refs,
            "provenance": "caller_supplied_signal_snapshot",
            "limitations": "Signal states are supplied by the caller; this record does not independently re-run source monitors.",
        }
        try:
            inserted, queued = store.record_investigation_bundle(
                investigation_id=payload.investigation_id,
                model_id=payload.model_id, model_version=payload.model_version,
                created_at=_now(), window_start=payload.window_start,
                window_end=payload.window_end, status=correlated["status"],
                rationale=correlated["rationale"], evidence=evidence,
                workspace_id=principal.workspace_id, actor=principal.credential_id,
                audit_action="investigation.created",
                audit_details={
                    "status": correlated["status"],
                    "provenance": evidence["provenance"],
                    "evidence_refs": payload.evidence_refs,
                },
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "created": True, "inserted": inserted,
            "investigation_id": payload.investigation_id,
            "status": correlated["status"], "rationale": correlated["rationale"],
            "evidence": evidence, "notification_deliveries_queued": queued,
        }

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/investigations")
    def list_investigations(
        model_id: str, model_version: str,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        return {"investigations": store.list_investigations(
            model_id=model_id, model_version=model_version,
        )}

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/alerts")
    def list_model_alerts(
        model_id: str, model_version: str, limit: int = 100,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="monitor:read", model_id=model_id)
        if not 1 <= limit <= 1000:
            raise HTTPException(status_code=422, detail="limit must be between 1 and 1000")
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        return {"alerts": store.list_alerts(
            model_id=model_id, model_version=model_version, limit=limit,
        )}

    @app.post("/api/v1/models/{model_id}/versions/{model_version}/alerts/{alert_id}/acknowledge")
    def acknowledge_model_alert(
        model_id: str, model_version: str, alert_id: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace,
            permission="investigation:write", model_id=model_id,
        )
        try:
            changed = store.acknowledge_alert(
                alert_id=alert_id, model_id=model_id, model_version=model_version,
                acknowledged_at=_now(), acknowledged_by=principal.credential_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "alert_id": alert_id, "acknowledged": True, "changed": changed,
            "audit_recorded": changed,
        }

    @app.post("/api/v1/security/api-keys", status_code=201)
    def create_api_key(
        payload: APIKeyCreateIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="credential:admin")
        try:
            require_role(payload.role)
            if not ROLE_PERMISSIONS[payload.role].issubset(principal.permissions):
                raise HTTPException(status_code=403, detail="cannot grant a role with greater permissions")
            if payload.expires_at is not None:
                expiry = store._parse_timestamp(payload.expires_at)
                if expiry <= store._parse_timestamp(_now()):
                    raise HTTPException(status_code=422, detail="expires_at must be in the future")
            raw_key, credential_id = issue_api_key()
            store.create_api_credential_with_audit(
                credential_id=credential_id,
                key_hash=hash_api_key(raw_key),
                workspace_id=principal.workspace_id,
                role=payload.role,
                created_at=_now(),
                expires_at=payload.expires_at,
                actor_credential_id=principal.credential_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "credential_id": credential_id,
            "workspace_id": principal.workspace_id,
            "role": payload.role,
            "api_key": raw_key,
            "warning": "This secret is shown once. Store it securely; it cannot be retrieved later.",
        }

    @app.get("/api/v1/security/api-keys")
    def list_api_keys(authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace")) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="credential:admin")
        return {"credentials": store.list_api_credentials(workspace_id=principal.workspace_id)}

    @app.delete("/api/v1/security/api-keys/{credential_id}")
    def revoke_api_key(
        credential_id: str, authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="credential:admin")
        if credential_id in {"bootstrap", principal.credential_id}:
            raise HTTPException(status_code=409, detail="cannot revoke the active or bootstrap credential")
        target = store.get_api_credential(
            credential_id=credential_id, workspace_id=principal.workspace_id,
        )
        if target is None:
            raise HTTPException(status_code=404, detail="credential not found or already revoked")
        if not ROLE_PERMISSIONS[target["role"]].issubset(principal.permissions):
            raise HTTPException(status_code=403, detail="cannot revoke a credential with greater permissions")
        revoked = store.revoke_api_credential_with_audit(
            credential_id=credential_id,
            workspace_id=principal.workspace_id,
            revoked_at=_now(),
            actor_credential_id=principal.credential_id,
            role=target["role"],
        )
        if not revoked:
            raise HTTPException(status_code=404, detail="credential not found or already revoked")
        return {"revoked": True, "credential_id": credential_id}

    @app.post("/api/v1/identity/memberships", status_code=201)
    def grant_identity_membership(
        payload: WorkspaceMembershipIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="identity:admin",
        )
        if oidc_verifier is None or oidc_issuer is None:
            raise HTTPException(status_code=503, detail="OIDC identity provider is not configured")
        try:
            require_role(payload.role)
            if not ROLE_PERMISSIONS[payload.role].issubset(principal.permissions):
                raise HTTPException(status_code=403, detail="cannot grant a role with greater permissions")
            changed = store.set_workspace_membership(
                issuer=oidc_issuer, subject=payload.subject,
                workspace_id=principal.workspace_id, role=payload.role,
                occurred_at=_now(), actor_credential_id=principal.credential_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "membership_updated": changed,
            "workspace_id": principal.workspace_id,
            "subject": payload.subject,
            "role": payload.role,
        }

    @app.get("/api/v1/identity/memberships")
    def list_identity_memberships(
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="identity:admin",
        )
        return {
            "memberships": store.list_workspace_memberships(
                workspace_id=principal.workspace_id,
            )
        }

    @app.delete("/api/v1/identity/memberships")
    def revoke_identity_membership(
        subject: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="identity:admin",
        )
        if oidc_issuer is None:
            raise HTTPException(status_code=503, detail="OIDC identity provider is not configured")
        try:
            revoked = store.revoke_workspace_membership(
                issuer=oidc_issuer, subject=subject,
                workspace_id=principal.workspace_id, occurred_at=_now(),
                actor_credential_id=principal.credential_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not revoked:
            raise HTTPException(status_code=404, detail="workspace membership not found")
        return {"revoked": True, "workspace_id": principal.workspace_id, "subject": subject}

    @app.post("/api/v1/workspaces", status_code=201)
    def create_workspace(
        payload: WorkspaceCreateIn,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="workspace:admin")
        if not principal.is_bootstrap:
            raise HTTPException(status_code=403, detail="only the bootstrap credential can create workspaces")
        try:
            raw_key, credential_id = issue_api_key()
            created_at = _now()
            store.create_workspace_with_credential(
                workspace_id=payload.workspace_id,
                name=payload.name,
                created_at=created_at,
                credential_id=credential_id,
                key_hash=hash_api_key(raw_key),
                role="admin",
                actor_workspace_id=principal.workspace_id,
                actor_credential_id=principal.credential_id,
            )
        except RegistryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "workspace_id": payload.workspace_id,
            "name": payload.name,
            "initial_admin_credential_id": credential_id,
            "initial_admin_api_key": raw_key,
            "warning": "The initial administrator secret is shown once. Store it securely.",
        }

    @app.get("/api/v1/security/audit")
    def list_security_audit(
        limit: int = 100,
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="audit:read")
        try:
            events = store.list_security_audit_events(
                workspace_id=principal.workspace_id, limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"events": events}

    @app.get("/api/v1/security/audit/verify")
    def verify_security_audit(
        authorization: str | None = Header(default=None), workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(authorization, workspace_id=workspace, permission="audit:read")
        return store.verify_security_audit_chain(workspace_id=principal.workspace_id)


    @app.post("/api/v1/retention/policies", status_code=201)
    def create_retention_policy(
        payload: RetentionPolicyIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="retention:admin",
        )
        try:
            inserted = store.create_retention_policy(
                workspace_id=principal.workspace_id, data_class=payload.data_class,
                policy_version=payload.policy_version, retention_days=payload.retention_days,
                enabled=payload.enabled, created_at=_now(),
                created_by=principal.credential_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RegistryConflictError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"created": True, "inserted": inserted,
                "workspace_id": principal.workspace_id,
                "data_class": payload.data_class, "policy_version": payload.policy_version}

    @app.post("/api/v1/retention/apply")
    def apply_retention_policy(
        payload: RetentionApplyIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="retention:admin",
        )
        try:
            return store.apply_retention_policy(
                workspace_id=principal.workspace_id, data_class=payload.data_class,
                policy_version=payload.policy_version, now=_now(),
                actor_credential_id=principal.credential_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/retention/holds", status_code=201)
    def create_retention_hold(
        payload: RetentionHoldIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="retention:admin",
        )
        try:
            inserted = store.add_retention_hold(
                workspace_id=principal.workspace_id, event_id=payload.event_id,
                reason_code=payload.reason_code, created_at=_now(),
                created_by=principal.credential_id,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"created": inserted, "event_id": payload.event_id}

    @app.delete("/api/v1/retention/holds/{event_id}")
    def release_retention_hold(
        event_id: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="retention:admin",
        )
        released = store.release_retention_hold(
            workspace_id=principal.workspace_id, event_id=event_id,
            occurred_at=_now(), released_by=principal.credential_id,
        )
        if not released:
            raise HTTPException(status_code=404, detail="active retention hold not found")
        return {"released": True, "event_id": event_id}


    @app.post("/api/v1/lifecycle/retraining/authorize", status_code=201)
    def authorize_retraining(
        payload: RetrainingAuthorizationIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="lifecycle:admin",
            model_id=payload.model_id,
        )
        try:
            persisted = store.list_investigations(
                model_id=payload.model_id, model_version=payload.model_version,
            )
            investigation = next(
                (item for item in persisted
                 if item["investigation_id"] == payload.investigation_id), None,
            )
            if investigation is None:
                raise LifecyclePolicyError("persisted investigation not found")
            evidence = investigation.get("evidence", {})
            if evidence.get("provenance") != "server_recomputed_from_persisted_event_store_snapshot":
                raise LifecyclePolicyError("investigation evidence is not server-recomputed")
            contract_evidence = evidence.get("evaluation_contract", {})
            if (
                contract_evidence.get("status") != "bound"
                or evidence.get("performance", {}).get("contract_bound") is not True
            ):
                raise LifecyclePolicyError(
                    "retraining requires performance evidence bound to one registered evaluation contract"
                )
            performance = evidence.get("performance", {})
            performance_state = performance.get("decision_state", "unknown")
            labeled_samples = performance.get("labeled_count", 0)
            last_approved = lifecycle_ledger.last_approved_retraining_at(
                workspace_id=principal.workspace_id, model_id=payload.model_id,
            )
            training_plan = None
            if payload.training_plan is not None:
                if training_orchestrator is None:
                    raise LifecyclePolicyError("training plan requires a file-backed training orchestrator")
                training_plan = training_orchestrator.prepare_training_plan(
                    workspace_id=principal.workspace_id, model_id=payload.model_id,
                    expected_model_version=payload.model_version,
                    snapshot_id=payload.training_plan.snapshot_id,
                    adapter_id=payload.training_plan.adapter_id,
                    candidate_version=payload.training_plan.candidate_version,
                    config=payload.training_plan.config,
                )
            result = lifecycle_ledger.authorize_retraining(
                request_id=payload.request_id, workspace_id=principal.workspace_id,
                model_id=payload.model_id, investigation_id=payload.investigation_id,
                requested_by=principal.credential_id, policy=retraining_policy,
                investigation_status=investigation["status"],
                performance_status=performance_state,
                labeled_samples=labeled_samples,
                last_retraining_at=last_approved,
                training_plan=training_plan,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TrainingError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ValueError, LifecyclePolicyError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"request_id": payload.request_id, "status": result.status,
                "reasons": result.reasons, "policy_id": result.policy_id,
                "policy_version": result.policy_version,
                "training_plan_bound": training_plan is not None}

    @app.post("/api/v1/lifecycle/retraining/{request_id}/approve")
    def approve_retraining(
        request_id: str, payload: LifecycleApprovalIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="lifecycle:admin",
        )
        try:
            request = lifecycle_ledger.get_retraining_request(
                request_id, workspace_id=principal.workspace_id,
            )
            if request is None:
                raise LifecyclePolicyError("retraining request not found in workspace")
            investigation = store.get_investigation(
                investigation_id=request["investigation_id"],
                model_id=request["model_id"],
            )
            if investigation is None:
                raise LifecyclePolicyError("persisted investigation for retraining request not found")
            evidence = investigation.get("evidence", {})
            performance = evidence.get("performance", {})
            contract_evidence = evidence.get("evaluation_contract", {})
            if (
                evidence.get("provenance") != "server_recomputed_from_persisted_event_store_snapshot"
                or contract_evidence.get("status") != "bound"
                or performance.get("contract_bound") is not True
            ):
                raise LifecyclePolicyError(
                    "retraining approval requires persisted performance evidence bound to one registered evaluation contract"
                )
            if (
                investigation.get("status") != "degraded"
                or performance.get("decision_state") != "degraded"
                or performance.get("labeled_count", 0) < retraining_policy.min_labeled_samples
            ):
                raise LifecyclePolicyError(
                    "retraining approval requires currently valid degraded performance evidence"
                )
            lifecycle_ledger.approve_retraining(
                request_id, workspace_id=principal.workspace_id,
                approved_by=principal.credential_id, reason=payload.reason,
                policy=retraining_policy,
            )
        except LifecyclePolicyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"approved": True, "request_id": request_id}

    @app.post("/api/v1/training/datasets", status_code=201)
    def register_training_dataset_snapshot(
        payload: TrainingDatasetSnapshotIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        if training_orchestrator is None:
            raise HTTPException(status_code=503, detail="training orchestration requires a file-backed event store")
        principal = authorize(
            authorization, workspace_id=workspace, permission="model:write",
            model_id=payload.model_id,
        )
        try:
            snapshot = DatasetSnapshot(
                snapshot_id=payload.snapshot_id, workspace_id=principal.workspace_id,
                model_id=payload.model_id, model_version=payload.model_version,
                source_id=payload.source_id, content_sha256=payload.content_sha256,
                sample_count=payload.sample_count, window_start=payload.window_start,
                window_end=payload.window_end, label_cutoff=payload.label_cutoff,
                evaluation_contract_id=payload.evaluation_contract_id,
                feature_schema_version=payload.feature_schema_version,
                created_by=principal.credential_id, created_at=_now(),
            )
            inserted = training_orchestrator.register_snapshot(snapshot)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, TrainingError) as exc:
            raise HTTPException(status_code=409 if isinstance(exc, TrainingError) else 422, detail=str(exc)) from exc
        return {"snapshot_id": snapshot.snapshot_id, "inserted": inserted}

    @app.post("/api/v1/lifecycle/retraining/{request_id}/jobs", status_code=202)
    def submit_training_job(
        request_id: str, payload: TrainingJobIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        if training_orchestrator is None:
            raise HTTPException(status_code=503, detail="training orchestration requires a file-backed event store")
        principal = authorize(
            authorization, workspace_id=workspace, permission="lifecycle:admin",
        )
        try:
            job_id = training_orchestrator.submit_job(
                job_id=uuid4().hex, workspace_id=principal.workspace_id,
                retraining_request_id=request_id, snapshot_id=payload.snapshot_id,
                adapter_id=payload.adapter_id, candidate_version=payload.candidate_version,
                idempotency_key=payload.idempotency_key, config=payload.config,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, TrainingError) as exc:
            raise HTTPException(status_code=409 if isinstance(exc, TrainingError) else 422, detail=str(exc)) from exc
        job = training_orchestrator.store.get_job(job_id, workspace_id=principal.workspace_id)
        return {"job_id": job_id, "status": job["status"] if job else "queued"}

    @app.get("/api/v1/training/jobs/{job_id}")
    def get_training_job(
        job_id: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        if training_orchestrator is None:
            raise HTTPException(status_code=503, detail="training orchestration requires a file-backed event store")
        principal = authorize(authorization, workspace_id=workspace, permission="model:read")
        job = training_orchestrator.store.get_job(job_id, workspace_id=principal.workspace_id)
        if job is None:
            raise HTTPException(status_code=404, detail="training job not found")
        authorize(
            authorization, workspace_id=principal.workspace_id, permission="model:read",
            model_id=job["model_id"],
        )
        return job

    @app.post("/api/v1/training/jobs/{job_id}/cancel")
    def cancel_training_job(
        job_id: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        if training_orchestrator is None:
            raise HTTPException(status_code=503, detail="training orchestration requires a file-backed event store")
        principal = authorize(authorization, workspace_id=workspace, permission="lifecycle:admin")
        job = training_orchestrator.store.get_job(job_id, workspace_id=principal.workspace_id)
        if job is None:
            raise HTTPException(status_code=404, detail="training job not found")
        authorize(
            authorization, workspace_id=principal.workspace_id, permission="lifecycle:admin",
            model_id=job["model_id"],
        )
        try:
            training_orchestrator.store.cancel_job(
                job_id, workspace_id=principal.workspace_id, actor=principal.credential_id,
            )
        except TrainingError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"job_id": job_id, "status": "cancelled"}

    @app.post("/api/v1/lifecycle/candidates/validate", status_code=201)
    def validate_candidate_model(
        payload: CandidateValidationIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="lifecycle:admin",
            model_id=payload.model_id,
        )
        try:
            if payload.temporal_policy not in {"independent_pairs", "ordered_blocks"}:
                raise ValueError("temporal_policy must be independent_pairs or ordered_blocks")
            if payload.temporal_policy == "ordered_blocks" and payload.block_length is None:
                raise ValueError("ordered_blocks requires an explicit block_length")
            if payload.temporal_policy == "independent_pairs" and payload.block_length is not None:
                raise ValueError("block_length is only valid with ordered_blocks")
            if payload.multiple_testing_family_size > 1 and not payload.multiple_testing_family_id:
                raise ValueError("multiple_testing_family_id is required when family_size exceeds one")
            constraints = {
                name: MetricConstraint(**rule)
                for name, rule in payload.constraints.items()
            }
            evidence_refs: tuple[str, ...] = ()
            if payload.incumbent_run_id or payload.candidate_run_id:
                if not payload.incumbent_run_id or not payload.candidate_run_id:
                    raise HTTPException(status_code=422, detail="both evaluation run IDs are required")
                if any(value is not None for value in (
                    payload.incumbent_metrics, payload.candidate_metrics,
                    payload.baseline_sample_size, payload.candidate_sample_size,
                )):
                    raise HTTPException(
                        status_code=422,
                        detail="do not mix evaluation run IDs with caller-supplied metrics or sample counts",
                    )
                incumbent_run = store.get_evaluation_run(
                    workspace_id=principal.workspace_id, run_id=payload.incumbent_run_id,
                )
                candidate_run = store.get_evaluation_run(
                    workspace_id=principal.workspace_id, run_id=payload.candidate_run_id,
                )
                if incumbent_run is None or candidate_run is None:
                    raise HTTPException(status_code=404, detail="evaluation run not found in workspace")
                evidence_refs = (payload.incumbent_run_id, payload.candidate_run_id)
                comparable_fields = (
                    "model_id", "contract_fingerprint", "performance_kind", "metric_name",
                    "window_start", "window_end", "labels_as_of",
                    "cohort_fingerprint", "evaluator_version", "evaluator_image_digest",
                )
                mismatched = (
                    incumbent_run["model_id"] != payload.model_id
                    or candidate_run["model_id"] != payload.model_id
                    or incumbent_run["model_version"] == candidate_run["model_version"]
                    or incumbent_run["cohort_fingerprint"] is None
                    or candidate_run["cohort_fingerprint"] is None
                    or any(incumbent_run[field] != candidate_run[field] for field in comparable_fields)
                )
                if mismatched:
                    result = ValidationResult(
                        "inconclusive", ("evaluation_runs_not_comparable",), {},
                    )
                elif set(constraints) != {incumbent_run["metric_name"]}:
                    result = ValidationResult(
                        "inconclusive", ("constraints_do_not_match_evaluation_run_metric",), {},
                    )
                else:
                    result = validate_candidate(
                        incumbent_run["metrics"], candidate_run["metrics"], constraints,
                        candidate_sample_size=candidate_run["sample_count"],
                        minimum_sample_size=payload.minimum_sample_size,
                        baseline_sample_size=incumbent_run["sample_count"],
                    )
                    expected_direction = incumbent_run["metric_name"] == "accuracy"
                    if (incumbent_run["metric_name"] in {"accuracy", "mae"}
                            and constraints[incumbent_run["metric_name"]].higher_is_better is not expected_direction):
                        result = ValidationResult(
                            "inconclusive", ("metric_direction_policy_mismatch",), result.comparisons,
                        )
                    if (result.status == "approved"
                            and incumbent_run["execution_attestation_verified"] is True
                            and candidate_run["execution_attestation_verified"] is True
                            and incumbent_run["cohort_identity_verified"] is True
                            and candidate_run["cohort_identity_verified"] is True
                            and incumbent_run["model_artifact_sha256"] is not None
                            and candidate_run["model_artifact_sha256"] is not None):
                        baseline_events = store.prediction_window(
                            model_id=payload.model_id,
                            model_version=incumbent_run["model_version"],
                            start=incumbent_run["window_start"],
                            end=incumbent_run["window_end"],
                            labels_as_of=incumbent_run["labels_as_of"],
                        )
                        candidate_events = store.prediction_window(
                            model_id=payload.model_id,
                            model_version=candidate_run["model_version"],
                            start=candidate_run["window_start"],
                            end=candidate_run["window_end"],
                            labels_as_of=candidate_run["labels_as_of"],
                        )
                        def index_members(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]] | None:
                            indexed: dict[str, dict[str, Any]] = {}
                            for event in events:
                                if event.get("label") is None:
                                    continue
                                member = event.get("cohort_member_fingerprint")
                                if (
                                    not isinstance(member, str)
                                    or re.fullmatch(r"sha256:[0-9a-f]{64}", member) is None
                                    or member in indexed
                                ):
                                    return None
                                indexed[member] = event
                            return indexed

                        baseline_by_member = index_members(baseline_events)
                        candidate_by_member = index_members(candidate_events)
                        if (
                            baseline_by_member is None or candidate_by_member is None
                            or not baseline_by_member
                            or set(baseline_by_member) != set(candidate_by_member)
                            or len(baseline_by_member) != incumbent_run["sample_count"]
                            or len(candidate_by_member) != candidate_run["sample_count"]
                        ):
                            result = ValidationResult(
                                "inconclusive",
                                ("paired_cohort_members_missing_duplicated_mismatched_or_count_inconsistent",),
                                result.comparisons,
                            )
                        else:
                            def event_instant(event: dict[str, Any]) -> datetime:
                                parsed = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
                                if parsed.tzinfo is None:
                                    raise ValueError("paired event timestamps must be timezone-aware")
                                return parsed.astimezone(timezone.utc)

                            baseline_order = sorted(
                                baseline_by_member,
                                key=lambda member: (event_instant(baseline_by_member[member]), member),
                            )
                            candidate_order = sorted(
                                candidate_by_member,
                                key=lambda member: (event_instant(candidate_by_member[member]), member),
                            )
                            same_member_times = all(
                                event_instant(baseline_by_member[member])
                                == event_instant(candidate_by_member[member])
                                for member in baseline_order
                            )
                            if baseline_order != candidate_order or not same_member_times:
                                result = ValidationResult(
                                    "inconclusive", ("paired_temporal_order_or_timestamp_mismatch",),
                                    result.comparisons,
                                )
                            else:
                                metric_name = incumbent_run["metric_name"]
                                baseline_values = []
                                candidate_values = []
                                invalid_reason = None
                                for member in baseline_order:
                                    baseline_event = baseline_by_member[member]
                                    candidate_event = candidate_by_member[member]
                                    old_label = baseline_event["label"]
                                    new_label = candidate_event["label"]
                                    if type(old_label) is not type(new_label) or old_label != new_label:
                                        invalid_reason = "paired_ground_truth_label_mismatch"
                                        break

                                    if metric_name == "accuracy":
                                        old_prediction = baseline_event["prediction"]
                                        new_prediction = candidate_event["prediction"]
                                        scalar_types = (str, int, float, bool)
                                        if (
                                            type(old_prediction) not in scalar_types
                                            or type(new_prediction) not in scalar_types
                                            or type(old_prediction) is not type(old_label)
                                            or type(new_prediction) is not type(new_label)
                                            or (isinstance(old_prediction, float) and not isfinite(old_prediction))
                                            or (isinstance(new_prediction, float) and not isfinite(new_prediction))
                                        ):
                                            invalid_reason = "paired_classification_values_invalid"
                                            break
                                        baseline_values.append(float(old_prediction == old_label))
                                        candidate_values.append(float(new_prediction == new_label))
                                    elif metric_name == "mae":
                                        raw_values = (
                                            baseline_event["prediction"], old_label,
                                            candidate_event["prediction"], new_label,
                                        )
                                        if any(
                                            isinstance(value, bool) or not isinstance(value, (int, float))
                                            for value in raw_values
                                        ):
                                            invalid_reason = "paired_regression_values_invalid"
                                            break
                                        try:
                                            old_prediction, old_label_value, new_prediction, new_label_value = (
                                                float(value) for value in raw_values
                                            )
                                        except (OverflowError, TypeError, ValueError):
                                            invalid_reason = "paired_regression_values_invalid"
                                            break
                                        if any(not isfinite(value) for value in (
                                            old_prediction, old_label_value, new_prediction, new_label_value,
                                        )):
                                            invalid_reason = "paired_regression_values_invalid"
                                            break
                                        old_error = abs(old_prediction - old_label_value)
                                        new_error = abs(new_prediction - new_label_value)
                                        if not isfinite(old_error) or not isfinite(new_error):
                                            invalid_reason = "paired_regression_values_invalid"
                                            break
                                        baseline_values.append(old_error)
                                        candidate_values.append(new_error)
                                    else:
                                        raise ValueError(
                                            "paired uncertainty supports only accuracy and mae evaluation runs"
                                        )

                                if invalid_reason is not None:
                                    result = ValidationResult(
                                        "inconclusive", (invalid_reason,), result.comparisons,
                                    )
                                elif result.status == "approved":
                                    effective_confidence = (
                                        1 - (1 - payload.confidence) / payload.multiple_testing_family_size
                                    )
                                    if effective_confidence > 0.999:
                                        raise ValueError(
                                            "multiple-testing correction exceeds supported confidence"
                                        )
                                    block_length = payload.block_length or 1
                                    seed = int.from_bytes(
                                        hashlib.sha256(
                                            (payload.incumbent_run_id + "\0" + payload.candidate_run_id).encode()
                                        ).digest()[:8],
                                        "big",
                                    )
                                    paired = compare_paired_block_bootstrap(
                                        baseline_values, candidate_values, block_length=block_length,
                                        confidence=effective_confidence,
                                        resamples=payload.bootstrap_resamples, seed=seed,
                                    )
                                    tolerance = constraints[metric_name].max_regression
                                    confirmed = (
                                        paired.upper < -tolerance if metric_name == "accuracy"
                                        else paired.lower > tolerance
                                    )
                                    uncertain = (
                                        paired.lower < -tolerance <= paired.upper if metric_name == "accuracy"
                                        else paired.lower <= tolerance < paired.upper
                                    )
                                    comparisons = {
                                        key: dict(value) for key, value in result.comparisons.items()
                                    }
                                    comparisons.setdefault(metric_name, {}).update({
                                        "paired_difference": paired.difference,
                                        "confidence_lower": paired.lower,
                                        "confidence_upper": paired.upper,
                                        "confidence": paired.confidence,
                                        "paired_sample_count": float(paired.sample_count),
                                        "bootstrap_resamples": float(paired.resamples),
                                        "block_length": float(paired.block_length),
                                        "multiple_testing_family_size": float(payload.multiple_testing_family_size),
                                        "method": paired.method,
                                    })
                                    reasons = list(result.reasons)
                                    if payload.multiple_testing_family_id:
                                        reasons.append("multiple_testing_family:" + payload.multiple_testing_family_id)
                                    if confirmed:
                                        reasons.append("statistically_confirmed_regression:" + metric_name)
                                        status = "rejected"
                                    elif uncertain:
                                        reasons.append(
                                            "statistical_uncertainty_overlaps_regression_tolerance:" + metric_name
                                        )
                                        status = "inconclusive"
                                    else:
                                        status = result.status
                                    result = ValidationResult(
                                        status, tuple(dict.fromkeys(reasons)), comparisons,
                                    )
            else:
                if any(value is None for value in (
                    payload.incumbent_metrics, payload.candidate_metrics,
                    payload.baseline_sample_size, payload.candidate_sample_size,
                )):
                    raise HTTPException(
                        status_code=422,
                        detail="provide both evaluation run IDs or all legacy metrics and sample counts",
                    )
                result = validate_candidate(
                    payload.incumbent_metrics, payload.candidate_metrics, constraints,
                    candidate_sample_size=payload.candidate_sample_size,
                    minimum_sample_size=payload.minimum_sample_size,
                    baseline_sample_size=payload.baseline_sample_size,
                )
            # Candidate eligibility requires two independently signed execution
            # attestations from operator-provisioned evaluator keys. Caller-supplied
            # metric payloads and unsigned runs can never pass this trust gate.
            trusted_execution = (
                incumbent_run is not None and candidate_run is not None
                and incumbent_run["execution_attestation_verified"] is True
                and candidate_run["execution_attestation_verified"] is True
                and incumbent_run["cohort_identity_verified"] is True
                and candidate_run["cohort_identity_verified"] is True
            ) if evidence_refs else False
            artifact_bound = (
                incumbent_run is not None and candidate_run is not None
                and incumbent_run["model_artifact_sha256"] is not None
                and candidate_run["model_artifact_sha256"] is not None
            ) if evidence_refs else False
            trust_reasons = []
            if not trusted_execution:
                trust_reasons.append("trusted_execution_attestation_required")
            if not artifact_bound:
                trust_reasons.append("model_artifact_binding_required")
            if trust_reasons:
                result = ValidationResult(
                    "inconclusive",
                    tuple(dict.fromkeys((*result.reasons, *trust_reasons))),
                    result.comparisons,
                )
            baseline_count = (
                incumbent_run["sample_count"] if evidence_refs else payload.baseline_sample_size
            )
            candidate_count = (
                candidate_run["sample_count"] if evidence_refs else payload.candidate_sample_size
            )
            decision_context = {
                "evidence_source": "persisted_evaluation_runs" if evidence_refs else "caller_supplied_metrics",
                "baseline_sample_size": baseline_count,
                "candidate_sample_size": candidate_count,
                "minimum_sample_size": payload.minimum_sample_size,
                "constraints": {
                    name: {
                        "minimum": rule.minimum,
                        "maximum": rule.maximum,
                        "higher_is_better": rule.higher_is_better,
                        "max_regression": rule.max_regression,
                    }
                    for name, rule in constraints.items()
                },
                "temporal_policy": payload.temporal_policy,
                "block_length": payload.block_length,
                "confidence": payload.confidence,
                "bootstrap_resamples": payload.bootstrap_resamples,
                "multiple_testing_family_id": payload.multiple_testing_family_id,
                "multiple_testing_family_size": payload.multiple_testing_family_size,
            }
            lifecycle_ledger.record_candidate_validation(
                candidate_id=payload.candidate_id, workspace_id=principal.workspace_id,
                model_id=payload.model_id, status=result.status,
                reasons=result.reasons, comparisons=result.comparisons,
                validated_by=principal.credential_id, evidence_refs=evidence_refs,
                decision_context=decision_context,
            )
        except (ValueError, TypeError, LifecyclePolicyError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"candidate_id": payload.candidate_id, "status": result.status,
                "reasons": result.reasons, "comparisons": result.comparisons,
                "evaluation_run_ids": list(evidence_refs),
                "decision_context": decision_context,
                "deployment_authorized": False}

    @app.post("/api/v1/models/{model_id}/versions/{model_version}/artifact", status_code=201)
    async def register_deployment_artifact(
        model_id: str, model_version: str, request: Request,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="lifecycle:admin",
            model_id=model_id,
        )
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/octet-stream":
            raise HTTPException(status_code=415, detail="artifact uploads require application/octet-stream")
        declared_length = request.headers.get("content-length")
        if declared_length is not None:
            try:
                if int(declared_length) > 256 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="artifact exceeds 256 MiB limit")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="invalid content-length") from exc
        controller = deployment_controller_for(principal.workspace_id)
        fd, temporary_path = tempfile.mkstemp(prefix=".artifact-upload-", dir=controller.root)
        size = 0
        try:
            with os.fdopen(fd, "wb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > 256 * 1024 * 1024:
                        raise HTTPException(status_code=413, detail="artifact exceeds 256 MiB limit")
                    output.write(chunk)
            if size == 0:
                raise HTTPException(status_code=422, detail="artifact body is empty")
            scoped_model = deployment_model_key(principal.workspace_id, model_id)
            digest = controller.register_artifact(
                scoped_model, model_version, temporary_path,
                config={"workspace_id": principal.workspace_id, "model_id": model_id},
            )
        except DeploymentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
        return {
            "model_id": model_id, "model_version": model_version,
            "sha256": "sha256:" + digest, "size_bytes": size,
            "deployment_mode": "local_artifact_pointer_only",
        }

    @app.post("/api/v1/lifecycle/canary/check", status_code=201)
    def check_deployment_canary(
        payload: CanaryCheckIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="deployment:approve",
            model_id=payload.model_id,
        )
        controller = deployment_controller_for(principal.workspace_id)
        try:
            start = datetime.fromisoformat(payload.window_start.replace("Z", "+00:00"))
            end = datetime.fromisoformat(payload.window_end.replace("Z", "+00:00"))
            if start.tzinfo is None or end.tzinfo is None or start >= end:
                raise ValueError("canary telemetry window must be timezone-aware and ordered")
            max_age_seconds = int(os.environ.get("MODELGUARD_CANARY_MAX_AGE_SECONDS", "86400"))
            if max_age_seconds < 1:
                raise ValueError("MODELGUARD_CANARY_MAX_AGE_SECONDS must be positive")
            now_utc = datetime.now(timezone.utc)
            age_seconds = (now_utc - end.astimezone(timezone.utc)).total_seconds()
            duration_seconds = (end - start).total_seconds()
            if age_seconds > max_age_seconds or age_seconds < -300:
                raise ValueError("canary telemetry window is stale or future-dated")
            if duration_seconds > max_age_seconds:
                raise ValueError("canary telemetry window exceeds the configured maximum age")
            if not all(isfinite(value) for value in (
                payload.maximum_error_rate, payload.maximum_p95_latency_ms,
                payload.maximum_regression, payload.p95_latency_ms, payload.regression,
            )):
                raise ValueError("canary metrics and thresholds must be finite")
            from modelguard.attestation import verify_canary_attestation
            attestation = payload.telemetry_attestation
            signed_fields = {
                "schema_version": 1,
                "workspace_id": principal.workspace_id,
                "deployment_id": payload.deployment_id,
                "model_id": payload.model_id,
                "model_version": payload.model_version,
                "window_start": payload.window_start,
                "window_end": payload.window_end,
                "requests": payload.requests,
                "errors": payload.errors,
                "p95_latency_ms": float(payload.p95_latency_ms),
                "regression": float(payload.regression),
                "minimum_requests": payload.minimum_requests,
                "maximum_error_rate": float(payload.maximum_error_rate),
                "maximum_p95_latency_ms": float(payload.maximum_p95_latency_ms),
                "maximum_regression": float(payload.maximum_regression),
                "agent_version": attestation.agent_version,
                "agent_image_digest": attestation.agent_image_digest,
            }
            scoped_model = deployment_model_key(principal.workspace_id, payload.model_id)
            artifact_digest = controller.artifact_digest(scoped_model, payload.model_version)
            if artifact_digest is None:
                raise HTTPException(status_code=404, detail="candidate artifact is not registered")
            signed_fields["artifact_sha256"] = "sha256:" + artifact_digest
            # The signature must cover the exact immutable artifact being tested.
            attestation_fingerprint = verify_canary_attestation(
                workspace_id=principal.workspace_id, key_id=attestation.key_id,
                signature=attestation.signature, fields=signed_fields,
            )
            lifecycle_result = lifecycle_ledger.record_canary(
                deployment_id=payload.deployment_id, workspace_id=principal.workspace_id,
                model_id=payload.model_id, checked_by=principal.credential_id,
                policy=CanaryPolicy(
                    minimum_requests=payload.minimum_requests,
                    maximum_error_rate=payload.maximum_error_rate,
                    maximum_p95_latency_ms=payload.maximum_p95_latency_ms,
                    maximum_regression=payload.maximum_regression,
                ),
                requests=payload.requests, errors=payload.errors,
                p95_latency_ms=payload.p95_latency_ms, regression=payload.regression,
                evidence_source="verified_signed_workspace_agent_telemetry",
            )
            deployment_result = controller.record_canary(
                scoped_model, payload.model_version,
                deployment_id=deployment_object_key(principal.workspace_id, payload.deployment_id),
                checked_by=principal.credential_id,
                requests=payload.requests, errors=payload.errors,
                p95_latency_ms=payload.p95_latency_ms, regression=payload.regression,
                minimum_requests=payload.minimum_requests,
                maximum_error_rate=payload.maximum_error_rate,
                maximum_p95_latency_ms=payload.maximum_p95_latency_ms,
                maximum_regression=payload.maximum_regression,
                attestation_fingerprint=attestation_fingerprint,
                window_start=payload.window_start, window_end=payload.window_end,
            )
            if deployment_result["status"] != lifecycle_result.status:
                raise LifecyclePolicyError("canary decision mismatch between lifecycle and deployment stores")
        except HTTPException:
            raise
        except (ValueError, LifecyclePolicyError, DeploymentError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "deployment_id": payload.deployment_id,
            "status": lifecycle_result.status,
            "reasons": lifecycle_result.reasons,
            "requests": lifecycle_result.requests,
            "error_rate": lifecycle_result.error_rate,
            "p95_latency_ms": lifecycle_result.p95_latency_ms,
            "regression": lifecycle_result.regression,
            "telemetry_attestation_verified": True,
            "attestation_fingerprint": attestation_fingerprint,
            "promotion_authorized": False,
            "deployment_mode": "local_artifact_pointer_only",
        }

    @app.post("/api/v1/lifecycle/deployments/approve", status_code=201)
    def approve_deployment_candidate(
        payload: DeploymentApprovalIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="deployment:approve",
            model_id=payload.model_id,
        )
        controller = deployment_controller_for(principal.workspace_id)
        validation = lifecycle_ledger.get_candidate_validation(
            payload.candidate_id, workspace_id=principal.workspace_id,
        )
        if validation is None or validation["model_id"] != payload.model_id:
            raise HTTPException(status_code=404, detail="candidate validation not found in workspace")
        if validation["status"] != "approved" or len(validation["evidence_refs"]) != 2:
            raise HTTPException(status_code=409, detail="candidate has no approved trusted evaluation evidence")
        incumbent = store.get_evaluation_run(
            workspace_id=principal.workspace_id, run_id=validation["evidence_refs"][0],
        )
        candidate = store.get_evaluation_run(
            workspace_id=principal.workspace_id, run_id=validation["evidence_refs"][1],
        )
        scoped_model = deployment_model_key(principal.workspace_id, payload.model_id)
        try:
            incumbent_artifact_digest = controller.artifact_digest(
                scoped_model, incumbent["model_version"],
            ) if incumbent is not None else None
            candidate_artifact_digest = controller.artifact_digest(
                scoped_model, payload.model_version,
            )
            incumbent_artifact_digest = (
                "sha256:" + incumbent_artifact_digest
                if incumbent_artifact_digest is not None else None
            )
            candidate_artifact_digest = (
                "sha256:" + candidate_artifact_digest
                if candidate_artifact_digest is not None else None
            )
        except DeploymentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if (
            incumbent is None or candidate is None
            or candidate["model_id"] != payload.model_id
            or candidate["model_version"] != payload.model_version
            or incumbent["model_version"] == candidate["model_version"]
            or incumbent["execution_attestation_verified"] is not True
            or candidate["execution_attestation_verified"] is not True
            or incumbent["cohort_identity_verified"] is not True
            or candidate["cohort_identity_verified"] is not True
            or incumbent_artifact_digest is None
            or candidate_artifact_digest is None
            or incumbent["model_artifact_sha256"] != incumbent_artifact_digest
            or candidate["model_artifact_sha256"] != candidate_artifact_digest
        ):
            raise HTTPException(status_code=409, detail="trusted candidate evaluation evidence is not bound to the registered immutable artifacts")
        try:
            controller.record_verified_candidate_validation(
                scoped_model, payload.model_version, status="approved",
                reasons=tuple(validation["reasons"]),
                comparisons=validation["comparisons"],
                evidence_refs=tuple(validation["evidence_refs"]),
                validated_by=principal.credential_id,
            )
            approval_id = controller.approve_candidate(
                scoped_model, payload.model_version,
                canary_deployment_id=deployment_object_key(
                    principal.workspace_id, payload.canary_deployment_id,
                ),
                approved_by=principal.credential_id, reason=payload.reason,
            )
        except (ValueError, DeploymentError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "approval_id": approval_id, "candidate_id": payload.candidate_id,
            "model_id": payload.model_id, "model_version": payload.model_version,
            "approved": True, "promotion_authorized": True,
            "deployment_mode": "local_artifact_pointer_only",
        }

    @app.post("/api/v1/lifecycle/deployments/promote", status_code=201)
    def promote_deployment_candidate(
        payload: DeploymentPromotionIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="deployment:approve",
            model_id=payload.model_id,
        )
        controller = deployment_controller_for(principal.workspace_id)
        try:
            result = controller.promote(
                deployment_model_key(principal.workspace_id, payload.model_id),
                payload.model_version, approval_id=payload.approval_id,
            )
        except (ValueError, DeploymentError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "model_id": payload.model_id, "model_version": result["current_version"],
            "rollback_version": result["rollback_version"],
            "deployment_mode": "local_artifact_pointer_only",
            "serving_runtime_changed": False,
        }

    @app.post("/api/v1/lifecycle/deployments/{model_id}/rollback", status_code=201)
    def rollback_deployment(
        model_id: str, payload: DeploymentRollbackIn,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="deployment:approve",
            model_id=model_id,
        )
        controller = deployment_controller_for(principal.workspace_id)
        try:
            result = controller.rollback(
                deployment_model_key(principal.workspace_id, model_id),
                approved_by=principal.credential_id, reason=payload.reason,
            )
        except (ValueError, DeploymentError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "model_id": model_id, "model_version": result["current_version"],
            "rollback_version": result["rollback_version"],
            "deployment_mode": "local_artifact_pointer_only",
            "serving_runtime_changed": False,
        }

    @app.get("/api/v1/lifecycle/deployments/{model_id}")
    def get_deployment_state(
        model_id: str,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="lifecycle:admin",
            model_id=model_id,
        )
        controller = deployment_controller_for(principal.workspace_id)
        try:
            current = controller.current(
                deployment_model_key(principal.workspace_id, model_id),
            )
        except DeploymentError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        public_current = None if current is None else {
            "model_id": model_id, "version": current["version"],
            "sha256": "sha256:" + current["sha256"], "config": current["config"],
        }
        return {
            "model_id": model_id, "current": public_current,
            "deployment_mode": "local_artifact_pointer_only",
            "serving_runtime_changed": False,
        }

    @app.get("/api/v1/lifecycle/deployments/{model_id}/audit")
    def list_deployment_audit(
        model_id: str, limit: int = 100,
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        principal = authorize(
            authorization, workspace_id=workspace, permission="lifecycle:admin",
            model_id=model_id,
        )
        controller = deployment_controller_for(principal.workspace_id)
        try:
            events = controller.list_audit(
                deployment_model_key(principal.workspace_id, model_id), limit,
            )
        except (ValueError, DeploymentError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"events": events, "deployment_mode": "local_artifact_pointer_only"}


    @app.get("/api/v1/lifecycle/audit/verify")
    def verify_lifecycle_audit(
        authorization: str | None = Header(default=None),
        workspace: str | None = Header(default=None, alias="X-ModelGuard-Workspace"),
    ) -> dict[str, Any]:
        authorize(authorization, workspace_id=workspace, permission="audit:read")
        return {"valid": lifecycle_ledger.verify_audit_chain()}

    return app
