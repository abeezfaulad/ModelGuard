"""Optional FastAPI registry and ingestion app; install modelguard[api] to use it."""
from __future__ import annotations

import os
import re
import secrets
from math import ceil, isfinite
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

try:
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel, Field
except ImportError as exc:  # pragma: no cover - exercised in minimal installs
    raise ImportError("Install ModelGuard API dependencies with: pip install 'modelguard[api]'") from exc

from modelguard.storage import SQLiteEventStore
from modelguard.storage.sqlite import EventConflictError, RegistryConflictError
from modelguard.monitoring.evidence import (
    compare_aggregate_profiles, confidence_reliability, correlate_evidence, distribution_drift,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class ModelIn(BaseModel):
    model_id: str = Field(min_length=1, max_length=200)
    display_name: str = Field(min_length=1, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ModelVersionIn(BaseModel):
    version: str = Field(min_length=1, max_length=100)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PredictionIn(BaseModel):
    event_id: str = Field(min_length=1, max_length=200)
    model_id: str = Field(min_length=1, max_length=200)
    model_version: str = Field(min_length=1, max_length=100)
    prediction_id: str = Field(min_length=1, max_length=200)
    occurred_at: str = Field(min_length=1, max_length=64)
    prediction: Any
    confidence: float | None = Field(default=None, ge=0, le=1)


class LabelIn(BaseModel):
    model_id: str = Field(min_length=1, max_length=200)
    prediction_id: str = Field(min_length=1, max_length=200)
    label: Any
    observed_at: str = Field(min_length=1, max_length=64)
    source: str = Field(default="ground-truth", min_length=1, max_length=200)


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
    performance_kind: str
    window_start: str = Field(min_length=1, max_length=64)
    window_end: str = Field(min_length=1, max_length=64)
    labels_as_of: str = Field(min_length=1, max_length=64)
    current_features: dict[str, Any]


def create_app(
    database: str = "modelguard.db",
    *,
    api_key: str | None = None,
    allow_unauthenticated: bool = False,
) -> FastAPI:
    """Create the API; unauthenticated operation requires an explicit unsafe opt-in."""
    expected_key = api_key or os.environ.get("MODELGUARD_API_KEY")
    if expected_key is None and not allow_unauthenticated:
        raise RuntimeError(
            "ModelGuard API authentication is not configured. Set api_key or "
            "MODELGUARD_API_KEY. For isolated tests only, explicitly set "
            "allow_unauthenticated=True."
        )
    store = SQLiteEventStore(database)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        store.close()

    app = FastAPI(title="ModelGuard API", version="0.2.0", lifespan=lifespan)
    app.state.event_store = store

    @app.middleware("http")
    async def authenticate_api_requests(request: Request, call_next):
        if expected_key and request.url.path.startswith("/api/v1/"):
            authorization = request.headers.get("Authorization", "")
            supplied = authorization.removeprefix("Bearer ").strip()
            if not secrets.compare_digest(supplied, expected_key):
                return JSONResponse(status_code=401, content={"detail": "invalid API credentials"})
        return await call_next(request)

    def authorize(authorization: str | None) -> None:
        if expected_key:
            supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
            if not secrets.compare_digest(supplied, expected_key):
                raise HTTPException(status_code=401, detail="invalid API credentials")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/models", status_code=201)
    def register_model(payload: ModelIn, authorization: str | None = Header(default=None)):
        authorize(authorization)
        try:
            inserted = store.register_model(
                model_id=payload.model_id, display_name=payload.display_name,
                created_at=_now(), metadata=payload.metadata,
            )
        except RegistryConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"registered": True, "inserted": inserted, "model_id": payload.model_id}

    @app.post("/api/v1/models/{model_id}/versions", status_code=201)
    def register_model_version(
        model_id: str, payload: ModelVersionIn,
        authorization: str | None = Header(default=None),
    ):
        authorize(authorization)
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

    @app.get("/api/v1/models")
    def list_models(authorization: str | None = Header(default=None)):
        authorize(authorization)
        return {"models": store.list_models()}

    @app.post("/api/v1/predictions")
    def prediction(payload: PredictionIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
        data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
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
    def label(payload: LabelIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
        data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        try:
            inserted = store.attach_label(**data)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"accepted": True, "inserted": inserted}

    @app.get("/api/v1/models/{model_id}/predictions/{prediction_id}/label")
    def latest_label(model_id: str, prediction_id: str,
                     authorization: str | None = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Evaluate a closed prediction window using only labels known by labels_as_of."""
        authorize(authorization)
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

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/monitoring/regression")
    def monitoring_regression(
        model_id: str, model_version: str, start: str, end: str,
        labels_as_of: str, min_samples: int = 30,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Evaluate numeric regression predictions using delayed labels."""
        authorize(authorization)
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Measure predicted-class confidence reliability against observed correctness."""
        authorize(authorization)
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Store aggregate feature histograms; raw feature rows are not accepted."""
        authorize(authorization)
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Compare current aggregate feature counts with a versioned reference profile."""
        authorize(authorization)
        profile = store.get_reference_profile(
            model_id=model_id, model_version=model_version, profile_id=payload.profile_id,
        )
        if profile is None:
            raise HTTPException(status_code=404, detail="reference profile not found")
        if payload.critical_psi < payload.warning_psi:
            raise HTTPException(status_code=422, detail="critical_psi must be >= warning_psi")
        if set(payload.current_features) != set(profile["features"]):
            raise HTTPException(status_code=422, detail="current feature names must exactly match reference profile")
        results = {}
        for name, baseline in profile["features"].items():
            current = payload.current_features[name]
            if not isinstance(current, dict) or current.get("kind") != baseline["kind"]:
                raise HTTPException(status_code=422, detail=f"feature {name!r} kind does not match reference")
            if baseline["kind"] == "numeric":
                if current.get("edges") != baseline["edges"]:
                    raise HTTPException(status_code=422, detail=f"numeric feature {name!r} must use reference edges")
            elif current.get("categories") != baseline["categories"]:
                raise HTTPException(status_code=422, detail=f"categorical feature {name!r} must use reference categories")
            try:
                result = distribution_drift(baseline["counts"], current.get("counts", []))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"feature {name!r}: {exc}") from exc
            if result["reference_count"] < payload.min_samples or result["current_count"] < payload.min_samples:
                state = "insufficient_evidence"
            elif result["psi"] >= payload.critical_psi:
                state = "high_shift"
            elif result["psi"] >= payload.warning_psi:
                state = "drift_detected"
            else:
                state = "within_threshold"
            results[name] = {**result, "status": state}
        states = [item["status"] for item in results.values()]
        overall = (
            "insufficient_evidence" if all(state == "insufficient_evidence" for state in states)
            else "drift_detected" if any(state in {"drift_detected", "high_shift"} for state in states)
            else "within_threshold" if all(state == "within_threshold" for state in states)
            else "mixed_evidence"
        )
        return {
            "model_id": model_id, "model_version": model_version,
            "reference_profile_id": payload.profile_id,
            "status": overall, "thresholds": {
                "warning_psi": payload.warning_psi, "critical_psi": payload.critical_psi,
                "minimum_samples_per_distribution": payload.min_samples,
            },
            "features": results,
            "interpretation": "distribution shift is a monitoring signal, not proof of model-quality degradation",
        }

    @app.post("/api/v1/operational-events", status_code=201)
    def operational_event(
        payload: OperationalEventIn,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize(authorization)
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize(authorization)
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize(authorization)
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
                actor="api_key_holder" if expected_key else "local_process",
                action="investigation_policy.created",
                model_id=model_id, model_version=model_version,
                entity_type="investigation_policy",
                entity_id=f"{payload.policy_id}:{payload.policy_version}",
                details={"policy": policy, "identity_is_shared_api_credential": bool(expected_key)},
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize(authorization)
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
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Recompute an investigation from one consistent persisted-data snapshot."""
        authorize(authorization)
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

        policy = inputs["policy"]["policy"]
        predictions = inputs["predictions"]
        labeled = [event for event in predictions if event["label"] is not None]
        performance: dict[str, Any] = {
            "status": "insufficient_evidence",
            "prediction_count": len(predictions),
            "labeled_count": len(labeled),
            "minimum_labeled_samples": policy["min_labeled_samples"],
            "metrics": None,
            "reason": None,
        }
        performance_state = "insufficient_evidence"
        if len(labeled) < policy["min_labeled_samples"]:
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
        drift_state = (
            "insufficient_evidence" if drift["status"] == "insufficient_evidence"
            else "drift_detected" if drift["status"] in {"drift_detected", "mixed_evidence"}
            else "within_threshold"
        )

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
                    "Operational health reflects submitted telemetry, not independently probed infrastructure.",
                    "This evaluation does not authorize retraining, validation, promotion or deployment.",
                ],
            },
        }
        try:
            inserted = store.record_investigation(
                investigation_id=payload.investigation_id,
                model_id=payload.model_id, model_version=payload.model_version,
                created_at=_now(), window_start=payload.window_start,
                window_end=payload.window_end, status=correlated["status"],
                rationale=correlated["rationale"], evidence=evidence,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if inserted:
            store.record_audit_event(
                occurred_at=_now(),
                actor="api_key_holder" if expected_key else "local_process",
                action="investigation.evaluated",
                model_id=payload.model_id, model_version=payload.model_version,
                entity_type="investigation",
                entity_id=payload.investigation_id,
                details={
                    "status": correlated["status"],
                    "policy_id": payload.policy_id,
                    "policy_version": payload.policy_version,
                    "provenance": evidence["provenance"],
                },
            )
        return {
            "created": True, "inserted": inserted,
            "investigation_id": payload.investigation_id,
            "status": correlated["status"], "rationale": correlated["rationale"],
            "evidence": evidence,
        }

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/audit")
    def list_audit_events(
        model_id: str, model_version: str, limit: int = 100,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize(authorization)
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        if not 1 <= limit <= 1000:
            raise HTTPException(status_code=422, detail="limit must be between 1 and 1000")
        return {"events": store.list_audit_events(
            model_id=model_id, model_version=model_version, limit=limit,
        )}

    @app.get("/api/v1/audit/verify")
    def verify_audit_chain(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
        return store.verify_audit_chain()

    @app.post("/api/v1/investigations", status_code=201)
    def create_investigation(
        payload: InvestigationIn,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Persist a traceable snapshot of supplied signal states and evidence references."""
        authorize(authorization)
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
            inserted = store.record_investigation(
                investigation_id=payload.investigation_id,
                model_id=payload.model_id, model_version=payload.model_version,
                created_at=_now(), window_start=payload.window_start,
                window_end=payload.window_end, status=correlated["status"],
                rationale=correlated["rationale"], evidence=evidence,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "created": True, "inserted": inserted,
            "investigation_id": payload.investigation_id,
            "status": correlated["status"], "rationale": correlated["rationale"],
            "evidence": evidence,
        }

    @app.get("/api/v1/models/{model_id}/versions/{model_version}/investigations")
    def list_investigations(
        model_id: str, model_version: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize(authorization)
        if not store.has_model_version(model_id=model_id, version=model_version):
            raise HTTPException(status_code=404, detail="model version not found")
        return {"investigations": store.list_investigations(
            model_id=model_id, model_version=model_version,
        )}

    return app
