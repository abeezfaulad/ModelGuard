import shutil
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from modelguard.api import create_app
from modelguard.deployment import DeploymentController, DeploymentError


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
        ).fetchone()[0] == 1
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
