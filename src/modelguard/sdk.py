"""Small standard-library client for sending prediction and label events."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from email.utils import parsedate_to_datetime
from threading import Event, Thread
from urllib.parse import quote, urlsplit
from typing import Any

from modelguard.buffer import BufferFullError, SQLiteTelemetryBuffer


class ModelGuardAPIError(RuntimeError):
    """Sanitized HTTP failure; exposes status classification without response content."""

    def __init__(
        self,
        status_code: int,
        *,
        retryable: bool,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds
        super().__init__(f"ModelGuard API returned HTTP {status_code}")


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
        ipaddress.ip_address(hostname)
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
        buffer_path: str | Path | None = None,
        max_buffer_events: int = 10_000,
        max_buffer_bytes: int = 64 * 1024 * 1024,
        buffer_scope_id: str | None = None,
        async_ingestion: bool = False,
        worker_batch_size: int = 25,
        worker_poll_interval: float = 0.25,
        backpressure_policy: str = "reject",
        enqueue_timeout: float = 1.0,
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
        if not isinstance(async_ingestion, bool):
            raise ValueError("async_ingestion must be a boolean")
        if (
            not isinstance(worker_batch_size, int)
            or isinstance(worker_batch_size, bool)
            or not 1 <= worker_batch_size <= 10_000
        ):
            raise ValueError("worker_batch_size must be an integer between 1 and 10000")
        worker_poll_value = _finite_number(
            worker_poll_interval, "worker_poll_interval", positive=True,
        )
        enqueue_timeout_value = _finite_number(enqueue_timeout, "enqueue_timeout")
        if enqueue_timeout_value < 0:
            raise ValueError("enqueue_timeout must be non-negative")
        if (
            not isinstance(backpressure_policy, str)
            or backpressure_policy not in {"reject", "block"}
        ):
            raise ValueError("backpressure_policy must be 'reject' or 'block'")
        if async_ingestion and buffer_path is None:
            raise ValueError("async_ingestion requires buffer_path for durable delivery")
        self.async_ingestion = async_ingestion
        self.worker_batch_size = worker_batch_size
        self.worker_poll_interval = worker_poll_value
        self.backpressure_policy = backpressure_policy
        self.enqueue_timeout = enqueue_timeout_value
        self._worker_stop = Event()
        self._worker_wakeup = Event()
        self._worker: Thread | None = None
        self._worker_last_error: str | None = None
        self._closing = False
        self._closed = False
        if buffer_scope_id is not None and (
            not isinstance(buffer_scope_id, str)
            or not buffer_scope_id.strip()
            or len(buffer_scope_id) > 128
        ):
            raise ValueError("buffer_scope_id must be a non-empty string of at most 128 characters")
        self._buffer = None
        if buffer_path is not None:
            auth_binding = (
                f"workspace:{workspace_id}"
                if workspace_id is not None
                else f"credential:{hashlib.sha256((api_key or '').encode('utf-8')).hexdigest()}"
                if buffer_scope_id is None
                else f"operator:{buffer_scope_id}"
            )
            scope_material = json.dumps(
                {
                    "api_url": self.api_url,
                    "model_name": model_name,
                    "auth_binding": auth_binding,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            scope_id = hashlib.sha256(scope_material.encode("utf-8")).hexdigest()
            self._buffer = SQLiteTelemetryBuffer(
                buffer_path,
                max_events=max_buffer_events,
                max_bytes=max_buffer_bytes,
                scope_id=scope_id,
            )
        if self.async_ingestion:
            self._worker = Thread(
                target=self._worker_loop,
                name="modelguard-telemetry-delivery",
                daemon=True,
            )
            self._worker.start()

    def _ensure_open(self) -> None:
        if self._closing or self._closed:
            raise RuntimeError("ModelGuardClient is closing or already closed")

    def _require_buffer(self) -> SQLiteTelemetryBuffer:
        self._ensure_open()
        if self._buffer is None:
            raise RuntimeError("configure buffer_path to use durable telemetry buffering")
        return self._buffer

    def _notify_worker(self) -> None:
        if self._worker is not None:
            self._worker_wakeup.set()

    def _enqueue_telemetry(
        self,
        *,
        queue_id: str,
        endpoint: str,
        payload: dict[str, Any],
    ) -> bool:
        """Enqueue under the configured explicit overflow policy; never silently drop."""
        buffer = self._require_buffer()
        if self.backpressure_policy == "reject":
            inserted = buffer.enqueue(queue_id=queue_id, endpoint=endpoint, payload=payload)
            self._notify_worker()
            return inserted

        payload_size = buffer.serialized_payload_size(payload)
        if payload_size > buffer.max_bytes:
            raise BufferFullError(
                "event payload exceeds the configured maximum buffer byte capacity"
            )
        deadline = time.monotonic() + self.enqueue_timeout
        while True:
            try:
                inserted = buffer.enqueue(queue_id=queue_id, endpoint=endpoint, payload=payload)
                self._notify_worker()
                return inserted
            except BufferFullError:
                self._notify_worker()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BufferFullError(
                        "telemetry buffer remained full until enqueue_timeout; no event was discarded"
                    ) from None
                time.sleep(min(self.worker_poll_interval, remaining))

    def _worker_loop(self) -> None:
        while not self._worker_stop.is_set():
            # Clear before draining so an enqueue racing with the drain leaves a wake signal.
            self._worker_wakeup.clear()
            try:
                result = self._flush(
                    limit=self.worker_batch_size,
                    timeout=None,
                    stop_event=self._worker_stop,
                )
                processed = result["sent"] + result["retried"] + result["dead_lettered"]
                if processed >= self.worker_batch_size:
                    continue
            except Exception as exc:  # Keep the durable queue recoverable after worker faults.
                self._worker_last_error = type(exc).__name__
            if self._worker_stop.is_set():
                break
            self._worker_wakeup.wait(self.worker_poll_interval)

    @property
    def worker_error(self) -> str | None:
        """Return the last worker exception type, without exposing exception text/secrets."""
        return self._worker_last_error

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
                    # Preserve a bounded server retry hint for an outer durable queue.
                    retry_after = None
                    header = exc.headers.get("Retry-After") if exc.headers else None
                    if retryable and header is not None:
                        retry_after = min(
                            max(
                                _retry_after_seconds(
                                    header,
                                    self.retry_backoff * (2 ** attempt),
                                ),
                                0.0,
                            ),
                            self.max_retry_backoff,
                        )
                    # Do not copy server-controlled bodies into ordinary application errors.
                    raise ModelGuardAPIError(
                        exc.code,
                        retryable=retryable,
                        retry_after_seconds=retry_after,
                    ) from None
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
        self._ensure_open()
        self._post("/api/v1/models", {
            "model_id": self.model_name,
            "display_name": display_name or self.model_name,
            "metadata": metadata or {},
        })

    def register_version(self, *, metadata: dict[str, Any] | None = None) -> None:
        """Register this immutable model version before sending predictions."""
        self._ensure_open()
        model_path = quote(self.model_name, safe="")
        self._post(f"/api/v1/models/{model_path}/versions", {
            "version": self.model_version,
            "metadata": metadata or {},
        })

    def register_feature_schema(
        self, *, schema_version: str, schema: dict[str, Any],
    ) -> None:
        """Register an immutable feature contract for this model version."""
        self._ensure_open()
        if not isinstance(schema_version, str) or not schema_version.strip():
            raise ValueError("schema_version must be a non-empty string")
        model_path = quote(self.model_name, safe="")
        version_path = quote(self.model_version, safe="")
        self._post(
            f"/api/v1/models/{model_path}/versions/{version_path}/feature-schemas",
            {"schema_version": schema_version, "schema": schema},
        )

    def log_prediction(
        self,
        prediction: Any,
        *,
        prediction_id: str | None = None,
        event_id: str | None = None,
        confidence: float | None = None,
        occurred_at: str | None = None,
        features: dict[str, Any] | None = None,
        schema_version: str | None = None,
        evaluation_contract_id: str | None = None,
        cohort_member_fingerprint: str | None = None,
    ) -> str:
        """Send prediction metadata; persist IDs to replay the same event across calls."""
        self._ensure_open()
        if prediction_id is None:
            prediction_id = str(uuid.uuid4())
        if event_id is None:
            event_id = prediction_id
        if not isinstance(prediction_id, str) or not prediction_id.strip():
            raise ValueError("prediction_id must be a non-empty string")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        if (features is None) != (schema_version is None):
            raise ValueError("features and schema_version must be supplied together")
        if features is not None and not isinstance(features, dict):
            raise ValueError("features must be an object")
        if schema_version is not None and (
            not isinstance(schema_version, str) or not schema_version.strip()
        ):
            raise ValueError("schema_version must be a non-empty string")
        payload = {
            "event_id": event_id,
            "model_id": self.model_name,
            "model_version": self.model_version,
            "prediction_id": prediction_id,
            "occurred_at": occurred_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "prediction": prediction,
            "confidence": confidence,
        }
        if features is not None:
            payload["features"] = features
            payload["schema_version"] = schema_version
        if evaluation_contract_id is not None:
            payload["evaluation_contract_id"] = evaluation_contract_id
        if cohort_member_fingerprint is not None:
            payload["cohort_member_fingerprint"] = cohort_member_fingerprint
        if self._buffer is not None:
            queue_id = "prediction:" + hashlib.sha256(event_id.encode("utf-8")).hexdigest()
            self._enqueue_telemetry(
                queue_id=queue_id,
                endpoint="/api/v1/predictions",
                payload=payload,
            )
        else:
            self._post("/api/v1/predictions", payload)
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
        self._ensure_open()
        if idempotency_key is None:
            idempotency_key = str(uuid.uuid4())
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        payload = {
            "model_id": self.model_name,
            "prediction_id": prediction_id,
            "label": label,
            "observed_at": observed_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": source,
            "idempotency_key": idempotency_key,
        }
        if self._buffer is not None:
            queue_material = f"{self.model_name}\0{prediction_id}\0{idempotency_key}"
            queue_id = "label:" + hashlib.sha256(queue_material.encode("utf-8")).hexdigest()
            self._enqueue_telemetry(
                queue_id=queue_id,
                endpoint="/api/v1/labels",
                payload=payload,
            )
        else:
            self._post("/api/v1/labels", payload)
        return idempotency_key

    def flush(
        self,
        *,
        limit: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, int]:
        """Deliver buffered events; optionally wait for pending/in-flight work to drain."""
        return self._flush(limit=limit, timeout=timeout, stop_event=None)

    def _flush(
        self,
        *,
        limit: int | None,
        timeout: float | None,
        stop_event: Event | None,
    ) -> dict[str, int]:
        buffer = self._require_buffer()
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or limit < 0
        ):
            raise ValueError("limit must be a non-negative integer or None")
        timeout_value = None if timeout is None else _finite_number(
            timeout, "timeout", positive=False,
        )
        if timeout_value is not None and timeout_value < 0:
            raise ValueError("timeout must be non-negative")
        deadline = None if timeout_value is None else time.monotonic() + timeout_value
        sent = retried = dead_lettered = 0
        processed = 0
        flush_id = uuid.uuid4().hex
        while limit is None or processed < limit:
            if stop_event is not None and stop_event.is_set():
                break
            item = buffer.claim_due(flush_id=flush_id)
            if item is None:
                status = buffer.status()
                outstanding = status["pending"] + status["in_flight"]
                if deadline is None or outstanding == 0:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(self.worker_poll_interval, remaining))
                # A new pass gets a fresh claim token: a delayed retry may now be due.
                flush_id = uuid.uuid4().hex
                continue
            processed += 1
            queue_id = item["queue_id"]
            try:
                self._post(item["endpoint"], item["payload"])
            except ModelGuardAPIError as exc:
                if exc.retryable:
                    delay = exc.retry_after_seconds
                    if delay is None:
                        delay = self.retry_backoff * (2 ** max(item["attempts"] - 1, 0))
                    delay = min(max(delay, 0.0), self.max_retry_backoff)
                    buffer.schedule_retry(
                        queue_id, reason_code=f"http_{exc.status_code}", delay_seconds=delay,
                    )
                    retried += 1
                else:
                    buffer.mark_dead_letter(queue_id, reason_code=f"http_{exc.status_code}")
                    dead_lettered += 1
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                UnicodeDecodeError,
            ):
                delay = min(
                    self.retry_backoff * (2 ** max(item["attempts"] - 1, 0)),
                    self.max_retry_backoff,
                )
                buffer.schedule_retry(
                    queue_id, reason_code="delivery_uncertain", delay_seconds=delay,
                )
                retried += 1
            else:
                buffer.mark_delivered(queue_id)
                sent += 1
        status = buffer.status()
        timed_out = int(
            deadline is not None
            and time.monotonic() >= deadline
            and status["pending"] + status["in_flight"] > 0
        )
        return {
            "sent": sent,
            "retried": retried,
            "dead_lettered": dead_lettered,
            "pending": status["pending"],
            "in_flight": status["in_flight"],
            "delivered": status["delivered"],
            "dead_letter": status["dead_letter"],
            "records": status["records"],
            "payload_bytes": status["payload_bytes"],
            "max_events": status["max_events"],
            "max_bytes": status["max_bytes"],
            "available_event_slots": status["available_event_slots"],
            "available_payload_bytes": status["available_payload_bytes"],
            "queue_depth": status["queue_depth"],
            "oldest_unfinished_age_seconds": status["oldest_unfinished_age_seconds"],
            "utilization_percent": status["utilization_percent"],
            "timed_out": timed_out,
        }

    def buffer_status(self) -> dict[str, int]:
        return self._require_buffer().status()

    def dead_letters(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return self._require_buffer().list_dead_letters(limit=limit)

    def requeue_dead_letter(self, queue_id: str) -> None:
        self._require_buffer().requeue_dead_letter(queue_id)
        self._notify_worker()

    def purge_delivered(self) -> int:
        return self._require_buffer().purge_delivered()

    def discard_dead_letter(self, queue_id: str) -> None:
        """Explicitly discard a dead-letter event after operator review."""
        self._require_buffer().discard_dead_letter(queue_id)

    def close(self, *, timeout: float = 5.0) -> dict[str, int] | None:
        """Stop background delivery and close the outbox without discarding queued work.

        Call `flush(timeout=...)` before close when the application wants to wait
        for remote acknowledgement. Pending items remain durable if not drained.
        """
        if self._closed:
            return None
        if self._buffer is None:
            return None
        timeout_value = _finite_number(timeout, "timeout", positive=False)
        if timeout_value < 0:
            raise ValueError("timeout must be non-negative")
        self._closing = True
        deadline = time.monotonic() + timeout_value
        if self._worker is not None:
            self._worker_stop.set()
            self._worker_wakeup.set()
            self._worker.join(max(0.0, deadline - time.monotonic()))
            if self._worker.is_alive():
                raise TimeoutError(
                    "telemetry delivery worker did not stop before timeout; "
                    "the outbox remains open and durable"
                )
        status = self._buffer.status()
        self._buffer.close()
        self._closed = True
        return status
