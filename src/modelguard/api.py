"""Optional FastAPI registry and ingestion app; install modelguard[api] to use it."""
from __future__ import annotations

import os
import secrets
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


def create_app(database: str = "modelguard.db", *, api_key: str | None = None) -> FastAPI:
    """Create an API app. Configure an API key before exposing it beyond localhost."""
    store = SQLiteEventStore(database)
    expected_key = api_key or os.environ.get("MODELGUARD_API_KEY")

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

    return app
