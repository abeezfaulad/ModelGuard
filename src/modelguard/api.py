"""Optional FastAPI ingestion app; install modelguard[api] to use it."""
from __future__ import annotations

import os
import secrets
from typing import Any

try:
    from fastapi import FastAPI, Header, HTTPException
    from pydantic import BaseModel, Field
except ImportError as exc:  # pragma: no cover - exercised in minimal installs
    raise ImportError("Install ModelGuard API dependencies with: pip install 'modelguard[api]'") from exc

from modelguard.storage import SQLiteEventStore
from modelguard.storage.sqlite import EventConflictError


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
    """Create an API app. Set an API key for non-local deployments."""
    store = SQLiteEventStore(database)
    app = FastAPI(title="ModelGuard API", version="0.1.0")
    app.state.event_store = store

    def authorize(authorization: str | None) -> None:
        expected = api_key or os.environ.get("MODELGUARD_API_KEY")
        if expected:
            supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
            if not secrets.compare_digest(supplied, expected):
                raise HTTPException(status_code=401, detail="invalid API credentials")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/v1/predictions")
    def prediction(payload: PredictionIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
        try:
            inserted = store.record_prediction(**payload.model_dump())
        except EventConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"accepted": True, "inserted": inserted, "prediction_id": payload.prediction_id}

    @app.post("/api/v1/labels")
    def label(payload: LabelIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
        try:
            inserted = store.attach_label(**payload.model_dump())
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

    @app.on_event("shutdown")
    def close_store() -> None:
        store.close()

    return app
