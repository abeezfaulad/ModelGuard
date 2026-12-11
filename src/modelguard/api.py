"""Optional FastAPI ingestion app; install modelguard[api] to use it."""
from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from typing import Any

try:
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.responses import JSONResponse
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
    """Create an API app. Configure an API key before exposing it beyond localhost."""
    store = SQLiteEventStore(database)
    expected_key = api_key or os.environ.get("MODELGUARD_API_KEY")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        store.close()

    app = FastAPI(title="ModelGuard API", version="0.1.0", lifespan=lifespan)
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

    @app.post("/api/v1/predictions")
    def prediction(payload: PredictionIn, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        authorize(authorization)
        data = payload.model_dump() if hasattr(payload, "model_dump") else payload.dict()
        try:
            inserted = store.record_prediction(**data)
        except EventConflictError as exc:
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

    return app
