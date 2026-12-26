"""Coordinated, integrity-checked backup bundles for single-host SQLite installs.

The caller must stop API/worker writers before creating a bundle. SQLite's online
backup API makes each database copy consistent; the explicit quiescence contract
makes the event store, lifecycle ledger, deployment databases and artifact tree
one application-level snapshot.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class BackupBundleError(RuntimeError):
    """A backup bundle is incomplete, inconsistent or unsafe to restore."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_tree(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise BackupBundleError(f"symbolic links are not allowed in deployment backups: {path}")
        if path.is_file():
            files.append(path)
        elif not path.is_dir():
            raise BackupBundleError(f"unsupported filesystem entry in deployment backup: {path}")
    return files


def _integrity_check(database: Path) -> None:
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            raise BackupBundleError(f"SQLite integrity check failed: {database.name}")
        foreign_keys = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_keys:
            raise BackupBundleError(f"SQLite foreign-key check failed: {database.name}")
    finally:
        connection.close()


def _normalize_and_verify_deployment_databases(
    deployment_root: Path, *, legacy_source_root: Path | None = None,
) -> None:
    for database in sorted(deployment_root.rglob("deployments.sqlite3")):
        controller_root = database.parent.resolve()
        connection = sqlite3.connect(database)
        connection.row_factory = sqlite3.Row
        try:
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "artifacts" not in tables:
                continue
            with connection:
                rows = connection.execute(
                    "SELECT model_id,version,path,sha256 FROM artifacts"
                ).fetchall()
                for row in rows:
                    stored = Path(row["path"])
                    if stored.is_absolute():
                        if legacy_source_root is None:
                            raise BackupBundleError(
                                "backup bundle contains an unmigrated absolute artifact path"
                            )
                        source_controller_root = controller_root
                        if legacy_source_root is not None:
                            try:
                                controller_relative = controller_root.relative_to(deployment_root.resolve())
                            except ValueError as exc:
                                raise BackupBundleError("controller database escaped deployment root") from exc
                            source_controller_root = legacy_source_root / controller_relative
                        try:
                            relative = stored.resolve().relative_to(source_controller_root.resolve())
                        except (OSError, ValueError) as exc:
                            raise BackupBundleError(
                                "legacy artifact path is outside its controller root"
                            ) from exc
                        if not relative.parts or relative.parts[0] != "artifacts":
                            raise BackupBundleError("legacy artifact path is outside artifacts/")
                        connection.execute(
                            "UPDATE artifacts SET path=? WHERE model_id=? AND version=?",
                            (relative.as_posix(), row["model_id"], row["version"]),
                        )
                    else:
                        relative = stored
                    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                        raise BackupBundleError("unsafe relative artifact path")
                    artifact = (controller_root / relative).resolve()
                    try:
                        artifact.relative_to(controller_root)
                    except ValueError as exc:
                        raise BackupBundleError("artifact path escapes controller root") from exc
                    if not artifact.is_file() or _sha256(artifact) != row["sha256"]:
                        raise BackupBundleError(
                            f"deployment artifact missing or checksum mismatch: {row['model_id']}@{row['version']}"
                        )
        finally:
            connection.close()
        _integrity_check(database)


def verify_backup_bundle(bundle: str | Path) -> dict[str, Any]:
    root = Path(bundle).expanduser().resolve(strict=True)
    # Reject symlinked entries before opening even the manifest.
    tree_files = _safe_tree(root)
    manifest_path = root / "manifest.json"
    if manifest_path not in tree_files:
        raise BackupBundleError("backup manifest must be a regular file")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BackupBundleError("backup manifest is missing or invalid") from exc
    if manifest.get("schema_version") != 1 or manifest.get("writes_quiesced") is not True:
        raise BackupBundleError("unsupported or uncoordinated backup bundle")
    expected = manifest.get("files")
    if not isinstance(expected, list):
        raise BackupBundleError("backup manifest file list is invalid")
    expected_by_path = {}
    for item in expected:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise BackupBundleError("backup manifest entry is invalid")
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts or relative.as_posix() in expected_by_path:
            raise BackupBundleError("backup manifest contains an unsafe or duplicate path")
        expected_by_path[relative.as_posix()] = item
    actual = {
        path.relative_to(root).as_posix()
        for path in tree_files
        if path != manifest_path
    }
    if actual != set(expected_by_path):
        raise BackupBundleError("backup bundle file set differs from its manifest")
    for relative, item in expected_by_path.items():
        path = root / relative
        if path.stat().st_size != item.get("size_bytes") or _sha256(path) != item.get("sha256"):
            raise BackupBundleError(f"backup checksum mismatch: {relative}")
    for name in ("event-store.sqlite3", "lifecycle-ledger.sqlite3"):
        _integrity_check(root / name)
    deployment_root = root / "deployments"
    if not deployment_root.is_dir():
        raise BackupBundleError("deployment root is missing from backup bundle")
    _normalize_and_verify_deployment_databases(deployment_root)
    return manifest


def create_backup_bundle(
    event_store: Any,
    lifecycle_ledger: Any,
    deployment_root: str | Path,
    destination: str | Path,
    *,
    writes_quiesced: bool,
    instance_id: str,
) -> Path:
    """Create an atomic bundle; caller must have stopped all application writers."""
    if writes_quiesced is not True:
        raise BackupBundleError("stop API and worker writers before coordinated backup")
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ValueError("instance_id is required")
    source_root = Path(deployment_root).expanduser().resolve(strict=True)
    if not source_root.is_dir():
        raise ValueError("deployment_root must be a directory")
    event_database = getattr(event_store, "_database_path", None)
    lifecycle_database = getattr(lifecycle_ledger, "_database_path", None)
    if not event_database or event_database == ":memory:":
        raise BackupBundleError("event store must use a file-backed SQLite database")
    if not lifecycle_database or lifecycle_database == ":memory:":
        raise BackupBundleError("lifecycle ledger must use a file-backed SQLite database")

    target = Path(destination).expanduser().resolve()
    if target == source_root or source_root in target.parents:
        raise ValueError("backup destination must be outside deployment_root")
    if target.exists():
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{target.name}.", dir=target.parent))
    try:
        event_store.backup_to(stage / "event-store.sqlite3")
        lifecycle_ledger.backup_to(stage / "lifecycle-ledger.sqlite3")
        shutil.copytree(source_root, stage / "deployments", symlinks=True)
        _safe_tree(stage / "deployments")
        _normalize_and_verify_deployment_databases(
            stage / "deployments", legacy_source_root=source_root,
        )
        _integrity_check(stage / "event-store.sqlite3")
        _integrity_check(stage / "lifecycle-ledger.sqlite3")
        files = []
        for path in _safe_tree(stage):
            relative = path.relative_to(stage).as_posix()
            files.append({
                "path": relative,
                "size_bytes": path.stat().st_size,
                "sha256": _sha256(path),
            })
        manifest = {
            "schema_version": 1,
            "instance_id": instance_id,
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "writes_quiesced": True,
            "files": files,
        }
        (stage / "manifest.json").write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        os.replace(stage, target)
        return target
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def restore_backup_bundle(bundle: str | Path, destination: str | Path) -> Path:
    """Verify and restore into a new isolated root; never overwrite a live install."""
    source = Path(bundle).expanduser().resolve(strict=True)
    verify_backup_bundle(source)
    target = Path(destination).expanduser().resolve()
    if target == source or source in target.parents:
        raise ValueError("restore destination must be outside backup bundle")
    if target.exists():
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{target.name}.", dir=target.parent))
    try:
        shutil.copy2(source / "event-store.sqlite3", stage / "event-store.sqlite3")
        shutil.copy2(source / "lifecycle-ledger.sqlite3", stage / "lifecycle-ledger.sqlite3")
        shutil.copytree(source / "deployments", stage / "deployments")
        shutil.copy2(source / "manifest.json", stage / "manifest.json")
        verify_backup_bundle(stage)
        _integrity_check(stage / "event-store.sqlite3")
        _integrity_check(stage / "lifecycle-ledger.sqlite3")
        _normalize_and_verify_deployment_databases(stage / "deployments")
        os.replace(stage, target)
        return target
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
