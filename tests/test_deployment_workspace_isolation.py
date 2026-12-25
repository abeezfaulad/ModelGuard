import hashlib
import shutil
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from modelguard.api import create_app
from modelguard.deployment import (
    DeploymentController, DeploymentError, migrate_legacy_workspace_model,
)


API_KEY = "workspace-deployment-isolation-test-key-32-characters"


def test_deployment_state_is_physically_isolated_between_workspaces(tmp_path):
    app = create_app(str(tmp_path / "workspace-deployment.db"), api_key=API_KEY)
    with TestClient(app):
        workspace_a = app.state.deployment_controller_for("workspace-a")
        workspace_b = app.state.deployment_controller_for("workspace-b")

        artifact_source = tmp_path / "workspace-a-artifact.bin"
        artifact_source.write_bytes(b"workspace-a-artifact")
        digest = workspace_a.register_artifact(
            "risk", "candidate", artifact_source,
        )
        assert len(digest) == 64
        assert workspace_a.current("risk") is None
        assert workspace_b.current("risk") is None
        assert workspace_a.db.execute(
            "SELECT COUNT(*) FROM artifacts"
        ).fetchone()[0] == 2
        assert workspace_b.db.execute(
            "SELECT COUNT(*) FROM artifacts"
        ).fetchone()[0] == 0
        assert workspace_a.root != workspace_b.root
        assert workspace_a.root.parent == workspace_b.root.parent

        assert stat.S_IMODE(workspace_a.root.stat().st_mode) == 0o700
        assert stat.S_IMODE(workspace_a.artifacts.stat().st_mode) == 0o700
        assert stat.S_IMODE((workspace_a.root / "deployments.sqlite3").stat().st_mode) == 0o600
        artifact_path = workspace_a.db.execute(
            "SELECT path FROM artifacts WHERE model_id=? AND version=?",
            ("risk", "candidate"),
        ).fetchone()[0]
        assert stat.S_IMODE(workspace_a._artifact_path(artifact_path).stat().st_mode) == 0o600

        workspace_a.record_verified_candidate_validation(
            "risk", "candidate", status="approved", reasons=(),
            comparisons={}, evidence_refs=("incumbent-run", "candidate-run"),
            validated_by="workspace-a-operator",
        )
        workspace_a.record_canary(
            "risk", "candidate", deployment_id="workspace-a-canary",
            checked_by="workspace-a-operator", requests=20, errors=0,
            p95_latency_ms=40, regression=0, minimum_requests=10,
            maximum_error_rate=0.05, maximum_p95_latency_ms=200,
            maximum_regression=0.05,
            attestation_fingerprint="sha256:" + "a" * 64,
        )
        approval_id = workspace_a.approve_candidate(
            "risk", "candidate", canary_deployment_id="workspace-a-canary",
            approved_by="workspace-a-operator", reason="workspace A approval",
        )
        with pytest.raises(DeploymentError):
            workspace_b.promote("risk", "candidate", approval_id=approval_id)
        promoted = workspace_a.promote(
            "risk", "candidate", approval_id=approval_id,
        )
        assert promoted["current_version"] == "candidate"
        assert workspace_b.current("risk") is None


    reopened = create_app(str(tmp_path / "workspace-deployment.db"), api_key=API_KEY)
    with TestClient(reopened):
        restored_a = reopened.state.deployment_controller_for("workspace-a")
        restored_b = reopened.state.deployment_controller_for("workspace-b")
        assert restored_a.current("risk")["version"] == "candidate"
        assert restored_b.current("risk") is None



def test_legacy_absolute_artifact_paths_migrate_and_survive_root_relocation(tmp_path):
    original_root = tmp_path / "deployment-original"
    artifact_source = tmp_path / "model.bin"
    artifact_source.write_bytes(b"portable-artifact")
    controller = DeploymentController(original_root)
    expected_digest = controller.register_artifact(
        "risk", "candidate", artifact_source,
    )
    controller.db.execute(
        "INSERT INTO deployments(model_id,current_version,rollback_version) VALUES(?,?,?)",
        ("risk", "candidate", None),
    )
    controller.db.commit()
    artifact_path = original_root / "artifacts" / "risk" / "candidate" / "model.artifact"

    # Simulate a database created by the earlier absolute-path format.
    controller.db.execute(
        "UPDATE artifacts SET path=? WHERE model_id=? AND version=?",
        (str(artifact_path), "risk", "candidate"),
    )
    controller.db.commit()
    controller.close()

    # Opening at the original root migrates the path to a root-relative value.
    migrated = DeploymentController(original_root)
    stored_path = migrated.db.execute(
        "SELECT path FROM artifacts WHERE model_id=? AND version=?",
        ("risk", "candidate"),
    ).fetchone()[0]
    assert not Path(stored_path).is_absolute()
    assert stored_path == "artifacts/risk/candidate/model.artifact"
    migrated.close()

    relocated_root = tmp_path / "deployment-restored-elsewhere"
    shutil.copytree(original_root, relocated_root)
    restored = DeploymentController(relocated_root)
    try:
        assert restored.artifact_digest("risk", "candidate") == expected_digest
        assert restored.has_artifact("risk", "candidate")
        assert restored.current("risk")["version"] == "candidate"
    finally:
        restored.close()



def test_legacy_shared_controller_migration_copies_only_selected_workspace(tmp_path):
    import hashlib

    legacy_root = tmp_path / "legacy-shared-controller"
    legacy = DeploymentController(legacy_root)
    workspace_a_key = (
        hashlib.sha256(b"workspace-a").hexdigest()[:16] + "-"
        + hashlib.sha256(b"risk").hexdigest()[:24]
    )
    workspace_a_other_key = (
        hashlib.sha256(b"workspace-a").hexdigest()[:16] + "-"
        + hashlib.sha256(b"credit").hexdigest()[:24]
    )
    workspace_b_key = (
        hashlib.sha256(b"workspace-b").hexdigest()[:16] + "-"
        + hashlib.sha256(b"risk").hexdigest()[:24]
    )
    source_a = tmp_path / "workspace-a.bin"
    source_a_other = tmp_path / "workspace-a-credit.bin"
    source_b = tmp_path / "workspace-b.bin"
    source_a.write_bytes(b"workspace-a-model")
    source_a_other.write_bytes(b"workspace-a-credit-model")
    source_b.write_bytes(b"workspace-b-model")
    digest_a = legacy.register_artifact(workspace_a_key, "v1", source_a)
    digest_a_other = legacy.register_artifact(workspace_a_other_key, "v1", source_a_other)
    legacy.register_artifact(workspace_b_key, "v1", source_b)
    with legacy.db:
        for key in (workspace_a_key, workspace_a_other_key, workspace_b_key):
            legacy.db.execute(
                "INSERT INTO deployments(model_id,current_version,rollback_version) VALUES(?,?,?)",
                (key, "v1", None),
            )
            legacy.db.execute(
                "INSERT INTO deployment_canaries VALUES(?,?,?,?,?,?,?)",
                (f"canary-{key}", key, "v1", "passed", "{}", "operator", "2026-12-25T00:00:00Z"),
            )
            legacy.db.execute(
                "INSERT INTO deployment_approvals VALUES(?,?,?,?,?,?,?)",
                (f"approval-{key}", key, "v1", "operator", "legacy approval", f"canary-{key}", None),
            )
            legacy.db.execute(
                "INSERT INTO candidate_validations "
                "(model_id,version,status,reasons_json,comparisons_json,validated_by,evidence_refs_json) "
                "VALUES(?,?,?,?,?,?,?)",
                (key, "v1", "approved", "[]", "{}", "operator", '["base","candidate"]'),
            )
            legacy.db.execute(
                "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) "
                "VALUES(?,?,?,?,?,?)",
                (key, "promote", None, "v1", "operator", "legacy deployment"),
            )

    target_root = tmp_path / "isolated" / "workspace-a"
    result = migrate_legacy_workspace_model(legacy_root, target_root, [workspace_a_key, workspace_a_other_key])
    assert result["artifact_count"] == 2
    assert result["record_count"] == 10
    assert result["source_preserved"] is True

    migrated = DeploymentController(target_root)
    try:
        assert migrated.artifact_digest(workspace_a_key, "v1") == digest_a
        assert migrated.artifact_digest(workspace_a_other_key, "v1") == digest_a_other
        assert migrated.current(workspace_a_key)["version"] == "v1"
        assert migrated.current(workspace_a_other_key)["version"] == "v1"
        assert migrated.db.execute(
            "SELECT COUNT(*) FROM deployment_canaries"
        ).fetchone()[0] == 1
        assert migrated.db.execute(
            "SELECT COUNT(*) FROM deployment_approvals"
        ).fetchone()[0] == 1
        assert migrated.db.execute(
            "SELECT COUNT(*) FROM candidate_validations"
        ).fetchone()[0] == 1
        assert migrated.db.execute(
            "SELECT COUNT(*) FROM deployment_audit"
        ).fetchone()[0] == 1
        assert migrated.db.execute(
            "SELECT COUNT(*) FROM artifacts WHERE model_id=?", (workspace_b_key,),
        ).fetchone()[0] == 0
    finally:
        migrated.close()

    # Migration is copy-first: the legacy shared controller remains recoverable.
    assert legacy.artifact_digest(workspace_a_key, "v1") == digest_a
    assert legacy.artifact_digest(workspace_b_key, "v1") is not None
    legacy.close()



def test_legacy_workspace_migration_fails_closed_on_corrupt_artifact(tmp_path):
    legacy_root = tmp_path / "legacy-controller"
    legacy = DeploymentController(legacy_root)
    model_key = (
        hashlib.sha256(b"workspace-a").hexdigest()[:16] + "-"
        + hashlib.sha256(b"risk").hexdigest()[:24]
    )
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"expected")
    legacy.register_artifact(model_key, "v1", artifact)
    row = legacy.db.execute(
        "SELECT path FROM artifacts WHERE model_id=? AND version=?", (model_key, "v1"),
    ).fetchone()
    legacy._artifact_path(row["path"]).write_bytes(b"tampered")

    target = tmp_path / "isolated-workspace"
    try:
        with pytest.raises(DeploymentError, match="missing or corrupt"):
            migrate_legacy_workspace_model(legacy_root, target, model_key)
        assert not target.exists()
        assert legacy.db.execute(
            "SELECT COUNT(*) FROM artifacts WHERE model_id=?", (model_key,),
        ).fetchone()[0] == 1
    finally:
        legacy.close()



def test_registry_driven_migration_places_each_workspace_in_api_root_layout(tmp_path):
    import hashlib

    from modelguard.storage import SQLiteEventStore
    from scripts.migrate_legacy_deployments import migrate

    event_database = tmp_path / "registry.sqlite3"
    store = SQLiteEventStore(event_database)
    store.create_workspace(
        workspace_id="default", name="Default", created_at="2026-12-25T00:00:00Z",
    )
    store.create_workspace(
        workspace_id="workspace-b", name="Workspace B", created_at="2026-12-25T00:00:00Z",
    )
    store.register_model(
        model_id="risk", display_name="Default risk",
        created_at="2026-12-25T00:00:00Z", workspace_id="default",
    )
    store.register_model(
        model_id="risk-b", display_name="Workspace B risk",
        created_at="2026-12-25T00:00:00Z", workspace_id="workspace-b",
    )

    legacy_root = tmp_path / "legacy"
    legacy = DeploymentController(legacy_root)
    default_key = (
        hashlib.sha256(b"default").hexdigest()[:16] + "-"
        + hashlib.sha256(b"risk").hexdigest()[:24]
    )
    workspace_b_key = (
        hashlib.sha256(b"workspace-b").hexdigest()[:16] + "-"
        + hashlib.sha256(b"risk-b").hexdigest()[:24]
    )
    default_source = tmp_path / "default.bin"
    workspace_b_source = tmp_path / "workspace-b.bin"
    default_source.write_bytes(b"default-artifact")
    workspace_b_source.write_bytes(b"workspace-b-artifact")
    default_digest = legacy.register_artifact(default_key, "v1", default_source)
    workspace_b_digest = legacy.register_artifact(workspace_b_key, "v1", workspace_b_source)

    target_root = tmp_path / "new-deployments"
    try:
        results = migrate(event_database, legacy_root, target_root)
        assert len(results) == 2
        default_controller = DeploymentController(target_root)
        workspace_b_root = (
            target_root / "workspaces" / hashlib.sha256(b"workspace-b").hexdigest()
        )
        workspace_b_controller = DeploymentController(workspace_b_root)
        try:
            assert default_controller.artifact_digest(default_key, "v1") == default_digest
            assert workspace_b_controller.artifact_digest(workspace_b_key, "v1") == workspace_b_digest
            assert default_controller.artifact_digest(workspace_b_key, "v1") is None
            assert workspace_b_controller.artifact_digest(default_key, "v1") is None
            assert (target_root / "workspace-migration.json").is_file()
            assert (workspace_b_root / "workspace-migration.json").is_file()
        finally:
            default_controller.close()
            workspace_b_controller.close()
    finally:
        legacy.close()
        store.close()
