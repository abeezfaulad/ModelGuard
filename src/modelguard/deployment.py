from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any


class DeploymentError(RuntimeError):
    """A deployment or rollback safety check failed."""


class DeploymentController:
    """Local artifact store with explicit approval, atomic pointers and exact rollback.

    This is a single-host local-mode controller, not a distributed deployment
    orchestrator. Artifacts are immutable and verified by SHA-256 before use.
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.root / "deployments.sqlite3"), timeout=5.0)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS artifacts (
                model_id TEXT NOT NULL, version TEXT NOT NULL,
                path TEXT NOT NULL, sha256 TEXT NOT NULL, config_json TEXT NOT NULL,
                PRIMARY KEY(model_id, version)
            );
            CREATE TABLE IF NOT EXISTS deployments (
                model_id TEXT PRIMARY KEY, current_version TEXT NOT NULL,
                rollback_version TEXT
            );
            CREATE TABLE IF NOT EXISTS deployment_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, model_id TEXT NOT NULL,
                action TEXT NOT NULL, from_version TEXT, to_version TEXT NOT NULL,
                actor TEXT NOT NULL, reason TEXT NOT NULL
            );
        """)

    @staticmethod
    def _valid(value: str, label: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value):
            raise ValueError(f"invalid {label}")
        return value

    @staticmethod
    def _digest(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()

    def register_artifact(self, model_id: str, version: str, source: str | Path,
                          *, config: dict[str, Any] | None = None) -> str:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        source_path = Path(source).resolve(strict=True)
        if not source_path.is_file():
            raise ValueError("artifact source must be a regular file")
        config_json = json.dumps(config or {}, sort_keys=True, separators=(",", ":"), allow_nan=False)
        destination_dir = self.artifacts / model_id / version
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / "model.artifact"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            existing = self.db.execute("SELECT sha256 FROM artifacts WHERE model_id=? AND version=?", (model_id, version)).fetchone()
            digest = self._digest(source_path)
            if existing:
                if existing["sha256"] != digest:
                    raise DeploymentError("artifact version is immutable and already has different content")
                return digest
            fd, temporary = tempfile.mkstemp(dir=destination_dir, prefix=".incoming-")
            os.close(fd)
            try:
                shutil.copyfile(source_path, temporary)
                copied = Path(temporary)
                if self._digest(copied) != digest:
                    raise DeploymentError("artifact checksum changed during copy")
                os.replace(copied, destination)
                self.db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)",
                                (model_id, version, str(destination), digest, config_json))
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return digest

    def promote(self, model_id: str, version: str, *, validation_status: str,
                approved_by: str, reason: str = "validated candidate") -> dict[str, str | None]:
        model_id = self._valid(model_id, "model_id")
        version = self._valid(version, "version")
        if validation_status != "approved":
            raise DeploymentError("candidate has not passed the validation gate")
        if not approved_by.strip():
            raise ValueError("approved_by is required")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            artifact = self.db.execute("SELECT path, sha256 FROM artifacts WHERE model_id=? AND version=?", (model_id, version)).fetchone()
            if artifact is None:
                raise DeploymentError("candidate artifact is not registered")
            if self._digest(Path(artifact["path"])) != artifact["sha256"]:
                raise DeploymentError("candidate artifact checksum verification failed")
            current = self.db.execute("SELECT current_version FROM deployments WHERE model_id=?", (model_id,)).fetchone()
            previous = current["current_version"] if current else None
            if previous == version:
                raise DeploymentError("candidate is already deployed")
            self.db.execute("INSERT INTO deployments(model_id,current_version,rollback_version) VALUES(?,?,?) ON CONFLICT(model_id) DO UPDATE SET current_version=excluded.current_version, rollback_version=excluded.rollback_version", (model_id, version, previous))
            self.db.execute("INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)", (model_id,"promote",previous,version,approved_by,reason))
        return {"model_id": model_id, "current_version": version, "rollback_version": previous}

    def rollback(self, model_id: str, *, approved_by: str, reason: str = "operator rollback") -> dict[str, str | None]:
        model_id = self._valid(model_id, "model_id")
        if not approved_by.strip():
            raise ValueError("approved_by is required")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT current_version,rollback_version FROM deployments WHERE model_id=?", (model_id,)).fetchone()
            if row is None or row["rollback_version"] is None:
                raise DeploymentError("no previous deployment is available")
            target, current = row["rollback_version"], row["current_version"]
            artifact = self.db.execute("SELECT path,sha256 FROM artifacts WHERE model_id=? AND version=?", (model_id,target)).fetchone()
            if artifact is None or self._digest(Path(artifact["path"])) != artifact["sha256"]:
                raise DeploymentError("rollback artifact is missing or fails checksum verification")
            self.db.execute("UPDATE deployments SET current_version=?,rollback_version=? WHERE model_id=?", (target,current,model_id))
            self.db.execute("INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) VALUES(?,?,?,?,?,?)", (model_id,"rollback",current,target,approved_by,reason))
        return {"model_id": model_id, "current_version": target, "rollback_version": current}

    def current(self, model_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT d.current_version,a.path,a.sha256,a.config_json FROM deployments d JOIN artifacts a ON a.model_id=d.model_id AND a.version=d.current_version WHERE d.model_id=?", (model_id,)).fetchone()
        if row is None:
            return None
        path = Path(row["path"])
        if self._digest(path) != row["sha256"]:
            raise DeploymentError("deployed artifact checksum verification failed")
        return {"model_id": model_id, "version": row["current_version"], "artifact_path": str(path), "sha256": row["sha256"], "config": json.loads(row["config_json"])}

    def close(self) -> None:
        self.db.close()
