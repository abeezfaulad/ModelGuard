"""Bounded durable local outbox for prediction and delayed-label telemetry."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from pathlib import Path
from threading import RLock
import time
from typing import Any


class BufferFullError(RuntimeError):
    """The bounded durable outbox has reached its configured capacity."""


class BufferConflictError(ValueError):
    """A queue identifier was reused for a different endpoint or payload."""


class BufferScopeError(RuntimeError):
    """An outbox was opened for a different service/model/workspace scope."""


_ALLOWED_ENDPOINTS = {"/api/v1/predictions", "/api/v1/labels"}
_REASON = re.compile(r"[a-z0-9_.-]{1,80}\Z")


class SQLiteTelemetryBuffer:
    """Crash-persistent SQLite outbox with explicit capacity and delivery states.

    The configured record/byte limits include pending, in-flight, delivered-history
    and dead-letter rows. Confirmed delivery history is pruned to a bounded tail;
    dead letters are retained until explicitly requeued or removed by an operator.
    """

    def __init__(
        self,
        database: str | Path,
        *,
        max_events: int = 10_000,
        max_bytes: int = 64 * 1024 * 1024,
        history_limit: int = 256,
        scope_id: str = "default",
    ) -> None:
        if not isinstance(database, (str, Path)) or not str(database).strip() or str(database) == ":memory:":
            raise ValueError("database must be a persistent filesystem path")
        for value, name in (
            (max_events, "max_events"),
            (max_bytes, "max_bytes"),
            (history_limit, "history_limit"),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if max_events < 1 or max_bytes < 1:
            raise ValueError("max_events and max_bytes must be positive")
        if not isinstance(scope_id, str) or not scope_id or len(scope_id) > 128:
            raise ValueError("scope_id must be a non-empty string of at most 128 characters")

        self.scope_id = scope_id
        self.database = Path(database).expanduser()
        self.database.parent.mkdir(parents=True, exist_ok=True)
        if self.database.is_symlink():
            raise ValueError("buffer database must not be a symbolic link")
        if not self.database.exists():
            descriptor = os.open(
                self.database,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            os.close(descriptor)
        os.chmod(self.database, 0o600)

        self.max_events = max_events
        self.max_bytes = max_bytes
        self.history_limit = history_limit
        self._lock = RLock()
        self._connection = sqlite3.connect(
            str(self.database), timeout=5.0, check_same_thread=False,
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA synchronous = FULL")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS telemetry_outbox (
                queue_id TEXT PRIMARY KEY,
                endpoint TEXT NOT NULL CHECK(endpoint IN ('/api/v1/predictions','/api/v1/labels')),
                payload_json TEXT NOT NULL,
                payload_bytes INTEGER NOT NULL CHECK(payload_bytes >= 0),
                state TEXT NOT NULL CHECK(state IN ('pending','in_flight','delivered','dead_letter')),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                next_attempt_at REAL NOT NULL DEFAULT 0,
                lease_until REAL,
                last_error TEXT,
                last_flush_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_telemetry_outbox_due
                ON telemetry_outbox(state, next_attempt_at, created_at);
            CREATE INDEX IF NOT EXISTS idx_telemetry_outbox_history
                ON telemetry_outbox(state, updated_at);
            CREATE TABLE IF NOT EXISTS telemetry_outbox_metadata (
                metadata_key TEXT PRIMARY KEY,
                metadata_value TEXT NOT NULL
            );
            """
        )
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            scope_record = self._connection.execute(
                "SELECT metadata_value FROM telemetry_outbox_metadata "
                "WHERE metadata_key='scope_id'"
            ).fetchone()
            if scope_record is None:
                existing_records = self._connection.execute(
                    "SELECT COUNT(*) FROM telemetry_outbox"
                ).fetchone()[0]
                if existing_records:
                    raise BufferScopeError(
                        "existing outbox records have no destination binding; "
                        "drain or migrate them explicitly"
                    )
                self._connection.execute(
                    "INSERT INTO telemetry_outbox_metadata(metadata_key, metadata_value) "
                    "VALUES ('scope_id', ?)",
                    (scope_id,),
                )
            elif scope_record["metadata_value"] != scope_id:
                raise BufferScopeError(
                    "buffer_path is already bound to a different API/model/workspace scope"
                )
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            self._connection.close()
            raise
        columns = {
            row["name"] for row in self._connection.execute("PRAGMA table_info(telemetry_outbox)")
        }
        if "last_flush_id" not in columns:
            self._connection.execute("ALTER TABLE telemetry_outbox ADD COLUMN last_flush_id TEXT")

    @staticmethod
    def serialized_payload_size(payload: dict[str, Any]) -> int:
        """Return canonical UTF-8 JSON payload size without writing to the outbox."""
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        return len(encoded)

    @staticmethod
    def _validate_queue_id(queue_id: str) -> None:
        if (
            not isinstance(queue_id, str)
            or not queue_id
            or len(queue_id) > 512
            or any(ord(character) < 32 for character in queue_id)
        ):
            raise ValueError("queue_id must be a non-empty identifier of at most 512 characters without control characters")

    @staticmethod
    def _now(value: float | None) -> float:
        result = time.time() if value is None else value
        if isinstance(result, bool) or not isinstance(result, (int, float)) or not math.isfinite(result):
            raise ValueError("timestamp must be a finite number")
        return float(result)

    def _prune_delivered(self, *, incoming_bytes: int = 0) -> None:
        """Trim delivered history to its target and under pressure to admit new work."""
        totals = self._connection.execute(
            "SELECT COUNT(*) AS records, COALESCE(SUM(payload_bytes),0) AS bytes "
            "FROM telemetry_outbox"
        ).fetchone()
        delivered = self._connection.execute(
            "SELECT queue_id, payload_bytes FROM telemetry_outbox "
            "WHERE state='delivered' ORDER BY updated_at ASC, queue_id ASC"
        ).fetchall()
        record_count = int(totals["records"])
        byte_count = int(totals["bytes"])
        delivered_count = len(delivered)
        for row in delivered:
            over_history = delivered_count > self.history_limit
            over_capacity = (
                record_count >= self.max_events
                or byte_count + incoming_bytes > self.max_bytes
            )
            if not over_history and not over_capacity:
                break
            self._connection.execute(
                "DELETE FROM telemetry_outbox WHERE queue_id=? AND state='delivered'",
                (row["queue_id"],),
            )
            record_count -= 1
            byte_count -= int(row["payload_bytes"])
            delivered_count -= 1

    def enqueue(self, *, queue_id: str, endpoint: str, payload: dict[str, Any]) -> bool:
        """Durably persist one event; return False for an exact replay."""
        self._validate_queue_id(queue_id)
        if endpoint not in _ALLOWED_ENDPOINTS:
            raise ValueError("endpoint is not an allowed telemetry ingestion route")
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        payload_json = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        payload_bytes = len(payload_json.encode("utf-8"))
        now = time.time()
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self._connection.execute(
                "SELECT endpoint, payload_json FROM telemetry_outbox WHERE queue_id = ?",
                (queue_id,),
            ).fetchone()
            if existing is not None:
                if (existing["endpoint"], existing["payload_json"]) == (endpoint, payload_json):
                    return False
                raise BufferConflictError("queue_id already exists with different content")

            self._prune_delivered(incoming_bytes=payload_bytes)
            totals = self._connection.execute(
                "SELECT COUNT(*) AS records, COALESCE(SUM(payload_bytes), 0) AS bytes "
                "FROM telemetry_outbox"
            ).fetchone()
            if totals["records"] >= self.max_events or totals["bytes"] + payload_bytes > self.max_bytes:
                raise BufferFullError("ModelGuard telemetry buffer is full; no event was discarded")

            self._connection.execute(
                "INSERT INTO telemetry_outbox("
                "queue_id, endpoint, payload_json, payload_bytes, state, attempts, "
                "next_attempt_at, lease_until, last_error, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, 'pending', 0, 0, NULL, NULL, ?, ?)",
                (queue_id, endpoint, payload_json, payload_bytes, now, now),
            )
        return True

    def claim_due(
        self,
        *,
        now: float | None = None,
        lease_seconds: float = 30.0,
        flush_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim one due event, once per flush cycle."""
        current = self._now(now)
        if (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, (int, float))
            or not math.isfinite(lease_seconds)
            or lease_seconds <= 0
        ):
            raise ValueError("lease_seconds must be finite and positive")
        if flush_id is not None and (
            not isinstance(flush_id, str) or not flush_id or len(flush_id) > 128
        ):
            raise ValueError("flush_id must be a non-empty string of at most 128 characters")
        query = (
            "SELECT * FROM telemetry_outbox WHERE ("
            "(state = 'pending' AND next_attempt_at <= ?) OR "
            "(state = 'in_flight' AND lease_until <= ?))"
        )
        parameters: list[Any] = [current, current]
        if flush_id is not None:
            query += " AND (last_flush_id IS NULL OR last_flush_id != ?)"
            parameters.append(flush_id)
        query += " ORDER BY created_at, queue_id LIMIT 1"
        with self._lock, self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(query, parameters).fetchone()
            if row is None:
                return None
            self._connection.execute(
                "UPDATE telemetry_outbox SET state='in_flight', attempts=attempts+1, "
                "lease_until=?, last_flush_id=?, updated_at=? WHERE queue_id=?",
                (current + float(lease_seconds), flush_id, current, row["queue_id"]),
            )
            claimed = self._connection.execute(
                "SELECT * FROM telemetry_outbox WHERE queue_id = ?", (row["queue_id"],)
            ).fetchone()
        result = dict(claimed)
        result["payload"] = json.loads(result.pop("payload_json"))
        return result

    def mark_delivered(self, queue_id: str, *, now: float | None = None) -> None:
        current = self._now(now)
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "UPDATE telemetry_outbox SET state='delivered', lease_until=NULL, "
                "last_error=NULL, updated_at=? WHERE queue_id=? AND state='in_flight'",
                (current, queue_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("queue item is not currently in flight")

    def schedule_retry(
        self, queue_id: str, *, reason_code: str, delay_seconds: float,
        now: float | None = None,
    ) -> None:
        current = self._now(now)
        if not _REASON.fullmatch(reason_code):
            raise ValueError("reason_code must be a short lowercase diagnostic code")
        if (
            isinstance(delay_seconds, bool)
            or not isinstance(delay_seconds, (int, float))
            or not math.isfinite(delay_seconds)
            or delay_seconds < 0
        ):
            raise ValueError("delay_seconds must be finite and non-negative")
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "UPDATE telemetry_outbox SET state='pending', lease_until=NULL, "
                "next_attempt_at=?, last_error=?, updated_at=? "
                "WHERE queue_id=? AND state='in_flight'",
                (current + float(delay_seconds), reason_code, current, queue_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("queue item is not currently in flight")

    def mark_dead_letter(self, queue_id: str, *, reason_code: str, now: float | None = None) -> None:
        current = self._now(now)
        if not _REASON.fullmatch(reason_code):
            raise ValueError("reason_code must be a short lowercase diagnostic code")
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "UPDATE telemetry_outbox SET state='dead_letter', lease_until=NULL, "
                "last_error=?, updated_at=? WHERE queue_id=? AND state='in_flight'",
                (reason_code, current, queue_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("queue item is not currently in flight")

    def requeue_dead_letter(self, queue_id: str, *, now: float | None = None) -> None:
        current = self._now(now)
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "UPDATE telemetry_outbox SET state='pending', next_attempt_at=?, "
                "lease_until=NULL, last_error=NULL, updated_at=? "
                "WHERE queue_id=? AND state='dead_letter'",
                (current, current, queue_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("dead-letter item was not found")

    def status(self) -> dict[str, int]:
        """Return queue depth, capacity and oldest outstanding-event age."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT state, COUNT(*) AS count, COALESCE(SUM(payload_bytes),0) AS bytes "
                "FROM telemetry_outbox GROUP BY state"
            ).fetchall()
            result = {
                "pending": 0, "in_flight": 0, "delivered": 0,
                "dead_letter": 0, "records": 0, "payload_bytes": 0,
            }
            for row in rows:
                result[row["state"]] = int(row["count"])
                result["records"] += int(row["count"])
                result["payload_bytes"] += int(row["bytes"])
            oldest = self._connection.execute(
                "SELECT MIN(created_at) FROM telemetry_outbox "
                "WHERE state IN ('pending','in_flight')"
            ).fetchone()[0]
            result.update({
                "max_events": self.max_events,
                "max_bytes": self.max_bytes,
                "available_event_slots": max(0, self.max_events - result["records"]),
                "available_payload_bytes": max(0, self.max_bytes - result["payload_bytes"]),
                "queue_depth": result["pending"] + result["in_flight"],
                "oldest_unfinished_age_seconds": (
                    max(0, int(time.time() - float(oldest))) if oldest is not None else 0
                ),
                "utilization_percent": (
                    min(100, int(max(
                        result["records"] / self.max_events,
                        result["payload_bytes"] / self.max_bytes,
                    ) * 100))
                ),
            })
            return result

    def list_dead_letters(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        with self._lock:
            rows = self._connection.execute(
                "SELECT queue_id, endpoint, attempts, last_error, created_at, updated_at "
                "FROM telemetry_outbox WHERE state='dead_letter' "
                "ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def purge_delivered(self) -> int:
        """Explicitly remove confirmed-delivered records and return the number removed."""
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "DELETE FROM telemetry_outbox WHERE state='delivered'"
            )
            return cursor.rowcount

    def discard_dead_letter(self, queue_id: str) -> None:
        """Explicitly discard one quarantined item after operator inspection."""
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "DELETE FROM telemetry_outbox WHERE queue_id=? AND state='dead_letter'",
                (queue_id,),
            )
            if cursor.rowcount != 1:
                raise LookupError("dead-letter item was not found")

    def close(self) -> None:
        with self._lock:
            self._connection.close()
