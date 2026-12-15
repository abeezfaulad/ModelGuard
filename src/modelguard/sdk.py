"""Small standard-library client for sending prediction and label events."""
from __future__ import annotations

import ipaddress
import json
import math
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit
from typing import Any


def _is_loopback_host(hostname: str) -> bool:
    """Return whether HTTP is safe to permit for a local development endpoint."""
    if hostname.lower() == "localhost" or hostname.lower().endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _validated_base_url(api_url: str) -> str:
    if not isinstance(api_url, str) or not api_url or any(ch.isspace() for ch in api_url):
        raise ValueError("api_url must be a valid HTTP(S) base URL")
    try:
        parsed = urlsplit(api_url)
        hostname = parsed.hostname
        # Accessing .port validates its syntax and range.
        parsed.port
    except ValueError as exc:
        raise ValueError("api_url must be a valid HTTP(S) base URL") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("api_url must be a valid HTTP(S) base URL without credentials, query or fragment")
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        try:
            ascii_host = hostname.encode("idna").decode("ascii").rstrip(".")
        except UnicodeError as exc:
            raise ValueError("api_url must contain a valid hostname") from exc
        labels = ascii_host.split(".")
        label_pattern = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
        if (
            not ascii_host
            or len(ascii_host) > 253
            or any(not re.fullmatch(label_pattern, label) for label in labels)
        ):
            raise ValueError("api_url must contain a valid hostname")
    if parsed.scheme == "http" and not _is_loopback_host(hostname):
        raise ValueError("remote ModelGuard endpoints require HTTPS; HTTP is allowed only for loopback development")
    return api_url.rstrip("/")


def _finite_number(value: Any, name: str, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        converted = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(converted) or (positive and converted <= 0):
        qualifier = "finite and positive" if positive else "finite"
        raise ValueError(f"{name} must be {qualifier}")
    return converted


def _retry_after_seconds(value: str | None, fallback: float) -> float:
    """Parse Retry-After delta-seconds or HTTP-date, falling back when malformed."""
    if value is None:
        return fallback
    candidate = value.strip()
    if candidate.isdigit():
        return float(int(candidate))
    try:
        retry_at = parsedate_to_datetime(candidate)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError, IndexError):
        return fallback


class ModelGuardClient:
    """Synchronous SDK with opt-in bounded retries; inference is never intercepted."""

    def __init__(
        self,
        api_url: str,
        model_name: str,
        model_version: str,
        *,
        api_key: str | None = None,
        workspace_id: str | None = None,
        timeout: float = 3.0,
        retry_attempts: int = 0,
        retry_backoff: float = 0.25,
        max_retry_backoff: float = 2.0,
    ) -> None:
        self.api_url = _validated_base_url(api_url)
        if not isinstance(model_name, str) or not model_name.strip():
            raise ValueError("model_name is required")
        if not isinstance(model_version, str) or not model_version.strip():
            raise ValueError("model_version is required")
        if api_key is not None and (
            not isinstance(api_key, str)
            or not api_key
            or any(ch.isspace() or ord(ch) < 32 for ch in api_key)
        ):
            raise ValueError("api_key must be a non-empty token without whitespace")
        if workspace_id is not None and (
            not isinstance(workspace_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", workspace_id)
        ):
            raise ValueError("workspace_id must be a valid workspace identifier")
        timeout_value = _finite_number(timeout, "timeout", positive=True)
        retry_backoff_value = _finite_number(retry_backoff, "retry_backoff")
        max_retry_backoff_value = _finite_number(max_retry_backoff, "max_retry_backoff")
        if retry_backoff_value < 0 or max_retry_backoff_value < 0:
            raise ValueError("retry backoff values must be non-negative")
        if (
            not isinstance(retry_attempts, int)
            or isinstance(retry_attempts, bool)
            or not 0 <= retry_attempts <= 5
        ):
            raise ValueError("retry_attempts must be an integer between 0 and 5")

        self.model_name = model_name
        self.model_version = model_version
        self.api_key = api_key
        self.workspace_id = workspace_id
        self.timeout = timeout_value
        self.retry_attempts = retry_attempts
        self.retry_backoff = retry_backoff_value
        self.max_retry_backoff = max_retry_backoff_value

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.workspace_id:
            headers["X-ModelGuard-Workspace"] = self.workspace_id
        # Serialize once so every retry sends byte-for-byte identical event data.
        body = json.dumps(payload, allow_nan=False).encode("utf-8")
        url = self.api_url + path

        for attempt in range(self.retry_attempts + 1):
            request = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or 500 <= exc.code <= 599
                if not retryable or attempt >= self.retry_attempts:
                    # Do not copy server-controlled bodies into ordinary application errors.
                    raise RuntimeError(f"ModelGuard API returned HTTP {exc.code}") from None
                fallback = self.retry_backoff * (2 ** attempt)
                delay = _retry_after_seconds(
                    exc.headers.get("Retry-After") if exc.headers else None,
                    fallback,
                )
                time.sleep(min(max(delay, 0.0), self.max_retry_backoff))
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt >= self.retry_attempts:
                    raise
                delay = min(self.retry_backoff * (2 ** attempt), self.max_retry_backoff)
                time.sleep(delay)

        raise RuntimeError("ModelGuard request exhausted its retry budget")

    def register_model(
        self, *, display_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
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

    def log_prediction(
        self,
        prediction: Any,
        *,
        prediction_id: str | None = None,
        event_id: str | None = None,
        confidence: float | None = None,
        occurred_at: str | None = None,
    ) -> str:
        """Send prediction metadata; persist IDs to replay the same event across calls."""
        if prediction_id is None:
            prediction_id = str(uuid.uuid4())
        if event_id is None:
            event_id = prediction_id
        if not isinstance(prediction_id, str) or not prediction_id.strip():
            raise ValueError("prediction_id must be a non-empty string")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        self._post("/api/v1/predictions", {
            "event_id": event_id,
            "model_id": self.model_name,
            "model_version": self.model_version,
            "prediction_id": prediction_id,
            "occurred_at": occurred_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "prediction": prediction,
            "confidence": confidence,
        })
        return prediction_id

    def log_label(
        self,
        prediction_id: str,
        label: Any,
        *,
        observed_at: str | None = None,
        source: str = "ground-truth",
        idempotency_key: str | None = None,
    ) -> str:
        """Append a delayed label; return its key so callers can persist and replay it."""
        if idempotency_key is None:
            idempotency_key = str(uuid.uuid4())
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        self._post("/api/v1/labels", {
            "model_id": self.model_name,
            "prediction_id": prediction_id,
            "label": label,
            "observed_at": observed_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": source,
            "idempotency_key": idempotency_key,
        })
        return idempotency_key
