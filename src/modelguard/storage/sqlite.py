"""Small local event store with idempotent ingestion and label corrections."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class EventConflictError(ValueError):
    """An identifier was reused for a different event payload."""


class SQLiteEventStore:
    """Persist predictions and delayed labels without storing feature payloads by default.

    Each write is transactional. Replaying an identical event is a no-op; reusing
    its event ID or prediction identity with different content is rejected.
    Label corrections are appended to an immutable history table.
    """

    def __init__(self, database: str | Path = ":memory:") -> None:
        # Keep sqlite3's transaction management enabled; each context below commits
        # or rolls back the complete read/compare/write operation.
        self._connection = sqlite3.connect(str(database), timeout=5.0)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS prediction_events (
                event_id TEXT PRIMARY KEY,
                model_id TEXT NOT NULL,
                model_version TEXT NOT NULL,
                prediction_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                prediction_json TEXT NOT NULL,
                confidence REAL,
                UNIQUE(model_id, prediction_id)
            );
            CREATE TABLE IF NOT EXISTS label_revisions (
                revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL REFERENCES prediction_events(event_id),
                label_json TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                source TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_prediction_model_time
                ON prediction_events(model_id, occurred_at);
            CREATE INDEX IF NOT EXISTS idx_label_event
                ON label_revisions(event_id, revision_id);
            """
        )

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

    def record_prediction(
        self,
        *,
        event_id: str,
        model_id: str,
        model_version: str,
        prediction_id: str,
        occurred_at: str,
        prediction: Any,
        confidence: float | None = None,
    ) -> bool:
        """Insert an event; return False for an exact replay."""
        required = (event_id, model_id, model_version, prediction_id, occurred_at)
        if any(not isinstance(value, str) or not value.strip() for value in required):
            raise ValueError("event and model identifiers and timestamp must be non-empty strings")
        if confidence is not None and not 0.0 <= confidence <= 1.0:
            raise ValueError("confidence must be between 0 and 1")
        payload = self._json(prediction)
        row_values = (model_id, model_version, prediction_id, occurred_at, payload, confidence)
        with self._connection:
            existing = self._connection.execute(
                "SELECT * FROM prediction_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if existing is not None:
                old = tuple(existing[key] for key in (
                    "model_id", "model_version", "prediction_id", "occurred_at",
                    "prediction_json", "confidence"
                ))
                if old == row_values:
                    return False
                raise EventConflictError("event_id already exists with different content")
            identity = self._connection.execute(
                "SELECT event_id FROM prediction_events WHERE model_id = ? AND prediction_id = ?",
                (model_id, prediction_id),
            ).fetchone()
            if identity is not None:
                raise EventConflictError("prediction_id already exists for this model")
            self._connection.execute(
                "INSERT INTO prediction_events VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event_id, *row_values),
            )
        return True

    def attach_label(
        self,
        *,
        model_id: str,
        prediction_id: str,
        label: Any,
        observed_at: str,
        source: str = "ground-truth",
    ) -> bool:
        """Append a delayed label or correction; exact duplicate labels are no-ops."""
        if not isinstance(observed_at, str) or not observed_at.strip():
            raise ValueError("observed_at must be a non-empty string")
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string")
        label_json = self._json(label)
        with self._connection:
            event = self._connection.execute(
                "SELECT event_id FROM prediction_events WHERE model_id = ? AND prediction_id = ?",
                (model_id, prediction_id),
            ).fetchone()
            if event is None:
                raise LookupError("no prediction found for model_id and prediction_id")
            latest = self._connection.execute(
                "SELECT label_json, observed_at, source FROM label_revisions "
                "WHERE event_id = ? ORDER BY revision_id DESC LIMIT 1",
                (event["event_id"],),
            ).fetchone()
            if latest is not None and tuple(latest) == (label_json, observed_at, source):
                return False
            self._connection.execute(
                "INSERT INTO label_revisions(event_id, label_json, observed_at, source) "
                "VALUES (?, ?, ?, ?)",
                (event["event_id"], label_json, observed_at, source),
            )
        return True

    def latest_label(self, *, model_id: str, prediction_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT l.label_json, l.observed_at, l.source, l.revision_id "
            "FROM label_revisions l JOIN prediction_events p ON p.event_id = l.event_id "
            "WHERE p.model_id = ? AND p.prediction_id = ? "
            "ORDER BY l.revision_id DESC LIMIT 1",
            (model_id, prediction_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "label": json.loads(row["label_json"]),
            "observed_at": row["observed_at"],
            "source": row["source"],
            "revision": row["revision_id"],
        }

    def close(self) -> None:
        self._connection.close()
