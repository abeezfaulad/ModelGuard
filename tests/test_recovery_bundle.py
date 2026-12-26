import json
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from modelguard.lifecycle import CanaryPolicy, LifecycleLedger
from modelguard.recovery import (
    BackupBundleError,
    create_backup_bundle,
    restore_backup_bundle,
    verify_backup_bundle,
)
from modelguard.storage import SQLiteEventStore
from modelguard.deployment import DeploymentController


def _fixture(tmp_path):
    event_path = tmp_path / "modelguard.sqlite3"
    lifecycle_path = tmp_path / "modelguard.sqlite3.lifecycle"
    deployment_root = tmp_path / "deployments"
    event_store = SQLiteEventStore(event_path)
    ledger = LifecycleLedger(lifecycle_path)
    ledger.record_canary(
        deployment_id="canary-1", workspace_id="default", model_id="risk",
        checked_by="test-operator", policy=CanaryPolicy(10, 0.05, 200, 0.05),
        requests=20, errors=0, p95_latency_ms=40, regression=0.01,
    )
    controller = DeploymentController(deployment_root)
    artifact = tmp_path / "candidate.bin"
    artifact.write_bytes(b"immutable-candidate-artifact")
    digest = controller.register_artifact("risk", "v2", artifact)
    controller.db.execute(
        "INSERT INTO deployments(model_id,current_version,rollback_version) VALUES(?,?,?)",
        ("risk", "v2", None),
    )
    controller.db.commit()
    return event_store, ledger, controller, deployment_root, digest


def test_coordinated_backup_requires_explicit_writer_quiescence(tmp_path):
    store, ledger, controller, deployment_root, _ = _fixture(tmp_path)
    try:
        with pytest.raises(BackupBundleError, match="stop API and worker writers"):
            create_backup_bundle(
                store, ledger, deployment_root, tmp_path / "backup",
                writes_quiesced=False, instance_id="test-instance",
            )
        assert not (tmp_path / "backup").exists()
    finally:
        controller.close()
        ledger.close()
        store.close()


def test_backup_destination_must_be_outside_deployment_root(tmp_path):
    store, ledger, controller, deployment_root, _ = _fixture(tmp_path)
    target = deployment_root / "nested-backup"
    try:
        with pytest.raises(ValueError, match="outside deployment_root"):
            create_backup_bundle(
                store, ledger, deployment_root, target,
                writes_quiesced=True, instance_id="nested-target",
            )
        assert not target.exists()
        assert not list(deployment_root.glob(".nested-backup.*"))
    finally:
        controller.close()
        ledger.close()
        store.close()


def test_coordinated_backup_restore_preserves_all_components_and_relocates_artifacts(tmp_path):
    store, ledger, controller, deployment_root, expected_digest = _fixture(tmp_path)
    try:
        artifact_row = controller.db.execute(
            "SELECT path FROM artifacts WHERE model_id=? AND version=?", ("risk", "v2"),
        ).fetchone()
        artifact_path = controller._artifact_path(artifact_row["path"])
        # Simulate the absolute paths stored by older controller databases.
        controller.db.execute(
            "UPDATE artifacts SET path=? WHERE model_id=? AND version=?",
            (str(artifact_path), "risk", "v2"),
        )
        controller.db.commit()

        bundle = create_backup_bundle(
            store, ledger, deployment_root, tmp_path / "backup-bundle",
            writes_quiesced=True, instance_id="test-instance",
        )
        manifest = verify_backup_bundle(bundle)
        assert manifest["instance_id"] == "test-instance"

        # The backup copy migrates old absolute paths; the live DB is untouched.
        live_path = controller.db.execute(
            "SELECT path FROM artifacts WHERE model_id=? AND version=?", ("risk", "v2"),
        ).fetchone()[0]
        assert Path(live_path).is_absolute()
        backup_controller_db = sqlite3.connect(bundle / "deployments" / "deployments.sqlite3")
        try:
            backup_path = backup_controller_db.execute(
                "SELECT path FROM artifacts WHERE model_id=? AND version=?", ("risk", "v2"),
            ).fetchone()[0]
            assert not Path(backup_path).is_absolute()
        finally:
            backup_controller_db.close()

        restored_root = restore_backup_bundle(bundle, tmp_path / "restored")
        restored_store = SQLiteEventStore(restored_root / "event-store.sqlite3")
        restored_ledger = LifecycleLedger(restored_root / "lifecycle-ledger.sqlite3")
        restored_controller = DeploymentController(restored_root / "deployments")
        try:
            assert restored_store._connection.execute(
                "SELECT workspace_id FROM workspaces WHERE workspace_id='default'"
            ).fetchone()[0] == "default"
            assert restored_store.verify_audit_chain()["valid"] is True
            assert restored_ledger.verify_audit_chain() is True
            assert restored_ledger.db.execute(
                "SELECT COUNT(*) FROM canary_checks"
            ).fetchone()[0] == 1
            assert restored_controller.artifact_digest("risk", "v2") == expected_digest
            assert restored_controller.current("risk")["version"] == "v2"
            assert restored_controller.has_artifact("risk", "v2")
            assert restored_store._connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert restored_ledger.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            restored_controller.close()
            restored_ledger.close()
            restored_store.close()
    finally:
        controller.close()
        ledger.close()
        store.close()


def test_backup_bundle_rejects_tampering_and_never_overwrites_restore_target(tmp_path):
    store, ledger, controller, deployment_root, _ = _fixture(tmp_path)
    try:
        bundle = create_backup_bundle(
            store, ledger, deployment_root, tmp_path / "backup-bundle",
            writes_quiesced=True, instance_id="test-instance",
        )
        # Existing restore targets are never overwritten, even for valid bundles.
        target = tmp_path / "existing-target"
        target.mkdir()
        marker = target / "keep.txt"
        marker.write_text("preserve")
        with pytest.raises(FileExistsError):
            restore_backup_bundle(bundle, target)
        assert marker.read_text() == "preserve"

        artifact = bundle / "deployments" / "artifacts" / "risk" / "v2" / "model.artifact"
        artifact.write_bytes(b"tampered")
        with pytest.raises(BackupBundleError, match="checksum mismatch"):
            verify_backup_bundle(bundle)
    finally:
        controller.close()
        ledger.close()
        store.close()


def test_restore_destination_must_be_outside_backup_bundle(tmp_path):
    store, ledger, controller, deployment_root, _ = _fixture(tmp_path)
    bundle = create_backup_bundle(
        store, ledger, deployment_root, tmp_path / "backup-bundle",
        writes_quiesced=True, instance_id="nested-restore-target",
    )
    target = bundle / "restored-inside-source"
    try:
        with pytest.raises(ValueError, match="outside backup bundle"):
            restore_backup_bundle(bundle, target)
        assert not target.exists()
        assert verify_backup_bundle(bundle)["instance_id"] == "nested-restore-target"
    finally:
        controller.close()
        ledger.close()
        store.close()


def test_restore_drill_records_snapshot_gap_and_local_restore_duration(tmp_path, record_property):
    store, ledger, controller, deployment_root, _ = _fixture(tmp_path)
    try:
        bundle = create_backup_bundle(
            store, ledger, deployment_root, tmp_path / "backup-bundle",
            writes_quiesced=True, instance_id="rpo-rto-test",
        )
        manifest = json.loads((bundle / "manifest.json").read_text())
        snapshot_time = manifest["created_at"]
        # A write after the coordinated snapshot must not appear after restore.
        snapshot_datetime = datetime.fromisoformat(snapshot_time.replace("Z", "+00:00"))
        post_backup_time = snapshot_datetime + timedelta(seconds=10)
        store.create_workspace(
            workspace_id="post-backup", name="Post backup",
            created_at=post_backup_time.isoformat().replace("+00:00", "Z"),
        )
        snapshot_gap_seconds = (post_backup_time - snapshot_datetime).total_seconds()
        started = time.monotonic()
        restored = restore_backup_bundle(bundle, tmp_path / "restore-drill")
        local_restore_seconds = time.monotonic() - started
        restored_store = SQLiteEventStore(restored / "event-store.sqlite3")
        try:
            ids = {
                row[0] for row in restored_store._connection.execute(
                    "SELECT workspace_id FROM workspaces"
                )
            }
            assert ids == {"default"}
            assert "post-backup" not in ids
            assert local_restore_seconds >= 0
            assert snapshot_time.endswith("Z")
            # The injected post-snapshot write is exactly ten seconds newer than
            # the snapshot and is therefore intentionally absent after restore.
            assert snapshot_gap_seconds == 10.0
            record_property("simulated_snapshot_gap_seconds", snapshot_gap_seconds)
            record_property("local_bundle_restore_seconds", local_restore_seconds)
        finally:
            restored_store.close()
    finally:
        controller.close()
        ledger.close()
        store.close()



def test_backup_bundle_cleans_staging_directory_after_component_failure(tmp_path, monkeypatch):
    store, ledger, controller, deployment_root, _ = _fixture(tmp_path)
    target = tmp_path / "failed-backup"
    def fail_backup(_destination):
        raise OSError("simulated destination filesystem full")
    monkeypatch.setattr(ledger, "backup_to", fail_backup)
    try:
        with pytest.raises(OSError, match="filesystem full"):
            create_backup_bundle(
                store, ledger, deployment_root, target,
                writes_quiesced=True, instance_id="failure-injection",
            )
        assert not target.exists()
        assert not list(tmp_path.glob(".failed-backup.*"))
    finally:
        controller.close()
        ledger.close()
        store.close()


def test_bundle_refuses_symlinked_deployment_artifact_tree(tmp_path):
    store, ledger, controller, deployment_root, _ = _fixture(tmp_path)
    outside = tmp_path / "outside-secret"
    outside.write_text("must not be copied")
    link = deployment_root / "artifacts" / "risk" / "v2" / "linked-secret"
    link.symlink_to(outside)
    try:
        with pytest.raises(BackupBundleError, match="symbolic links"):
            create_backup_bundle(
                store, ledger, deployment_root, tmp_path / "symlink-backup",
                writes_quiesced=True, instance_id="symlink-injection",
            )
        assert not (tmp_path / "symlink-backup").exists()
    finally:
        controller.close()
        ledger.close()
        store.close()
