"""Small standard-library client for sending prediction and label events."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
import uuid
from urllib.parse import quote
from typing import Any


class ModelGuardClient:
    """Synchronous SDK. Network failures raise; inference is never intercepted."""

    def __init__(self, api_url: str, model_name: str, model_version: str,
                 *, api_key: str | None = None, timeout: float = 3.0) -> None:
        if not api_url.startswith(("http://", "https://")):
            raise ValueError("api_url must be an HTTP(S) URL")
        if not model_name.strip() or not model_version.strip():
            raise ValueError("model_name and model_version are required")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.api_url = api_url.rstrip("/")
        self.model_name = model_name
        self.model_version = model_version
        self.api_key = api_key
        self.timeout = timeout

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            self.api_url + path,
            data=json.dumps(payload, allow_nan=False).encode("utf-8"),
            headers=headers, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read(2048).decode("utf-8", errors="replace")
            raise RuntimeError(f"ModelGuard API returned HTTP {exc.code}: {detail}") from exc

    def register_model(self, *, display_name: str | None = None,
                       metadata: dict[str, Any] | None = None) -> None:
        """Register this external model identity before sending predictions."""
        self._post("/api/v1/models", {
            "model_id": self.model_name,
            "display_name": display_name or self.model_name,
            "metadata": metadata or {},
        })

    def register_version(self, *, metadata: dict[str, Any] | None = None) -> None:
        """Register this immutable model version before sending predictions."""
        model_path = quote(self.model_name, safe="")
        self._post(f"/api/v1/models/{model_path}/versions", {
            "version": self.model_version,
            "metadata": metadata or {},
        })

    def log_prediction(self, prediction: Any, *, prediction_id: str | None = None,
                       confidence: float | None = None,
                       occurred_at: str | None = None) -> str:
        """Send prediction metadata; features are deliberately not accepted by default."""
        prediction_id = prediction_id or str(uuid.uuid4())
        self._post("/api/v1/predictions", {
            "event_id": str(uuid.uuid4()), "model_id": self.model_name,
            "model_version": self.model_version, "prediction_id": prediction_id,
            "occurred_at": occurred_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "prediction": prediction, "confidence": confidence,
        })
        return prediction_id

    def log_label(self, prediction_id: str, label: Any, *,
                  observed_at: str | None = None, source: str = "ground-truth") -> None:
        self._post("/api/v1/labels", {
            "model_id": self.model_name, "prediction_id": prediction_id,
            "label": label,
            "observed_at": observed_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": source,
        })
