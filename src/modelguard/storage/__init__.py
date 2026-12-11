"""Local persistence adapters."""

from .sqlite import SQLiteEventStore

__all__ = ["SQLiteEventStore"]
