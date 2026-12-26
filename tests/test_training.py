from __future__ import annotations

import hashlib
import sqlite3

import pytest

from fastapi.testclient import TestClient
from pathlib import Path

from modelguard.api import create_app
from modelguard.deployment import DeploymentController
from modelguard.lifecycle import LifecycleLedger, RetrainingPolicy
from modelguard.storage import SQLiteEventStore
from modelguard.training import (
    DatasetSnapshot,
    TrainingError,
    TrainingOrchestrator,
    TrainingResourceLimits,
    TrainingResult,
    TrainingConflictError,
)


CONTRACT = {
    "schema_version": 1,
    "task": {
        "kind": "binary_classification", "metric": "accuracy",
        "label_definition": "ground-truth binary outcome", "positive_label": "1",
    },
    "input": {
        "schema_fingerprint": "sha256:" + "1" * 64,
        "preprocessing_fingerprint": "sha256:" + "2" * 64,
    },
    "population": {
        "definition_fingerprint": "sha256:" + "3" * 64,
        "sampling_fingerprint": "sha256:" + "4" * 64,
    },
    "evaluation": {
        "protocol_version": "v1", "exclusions_fingerprint": "sha256:" + "5" * 64,
        "aggregation": "per_observation",
    },
}


class FakeIsolatedAdapter:
    adapter_id = "cpu-tabular"
    version = "1.0"
    isolation_mode = "container"
    network_access = False
    enforces_resource_limits = True

    def run(self, *, job_id, snapshot, config, output_dir, resource_limits):
        assert resource_limits.network_access is False
        assert resource_limits.cpu_cores == 1
        artifact = output_dir / "candidate.bin"
        artifact.write_bytes(b"trained-candidate:" + snapshot.content_sha256.encode())
        return TrainingResult(
            artifact_path=artifact,
            metrics={"training_loss": 0.12},
            metadata={"trainer": "test-adapter", "dataset_samples": snapshot.sample_count},
            mlflow_run_id="run-test-1",
        )


def setup_training(tmp_path):
    event_store = SQLiteEventStore(tmp_path / "events.sqlite3")
    event_store.register_model(
        model_id="fraud", display_name="Fraud model", created_at="2026-12-26T00:00:00Z",
        workspace_id="default",
    )
    event_store.register_model_version(
        model_id="fraud", version="1", created_at="2026-12-26T00:00:00Z",
    )
    event_store.register_evaluation_contract(
        workspace_id="default", model_id="fraud", contract_id="eval-v1",
        contract=CONTRACT, created_at="2026-12-26T00:00:00Z", created_by="operator",
    )
    ledger = LifecycleLedger(tmp_path / "lifecycle.sqlite3")
    policy = RetrainingPolicy(
        policy_id="production", version="1", enabled=True, min_labeled_samples=10,
        cooldown_seconds=0,
    )
    controller = DeploymentController(tmp_path / "deployments")
    adapters = {"cpu-tabular": FakeIsolatedAdapter()}
    orchestrator = TrainingOrchestrator(
        event_store=event_store, lifecycle_ledger=ledger,
        deployment_controller_for=lambda workspace_id: controller,
        adapters=adapters, workspace_root=tmp_path / "training-work",
        retraining_policy=policy,
        resource_limits=TrainingResourceLimits(
            cpu_cores=1, memory_mb=1024, timeout_seconds=120, max_attempts=2,
        ),
    )
    snapshot = DatasetSnapshot(
        snapshot_id="snapshot-1", workspace_id="default", model_id="fraud",
        model_version="1", source_id="warehouse/fraud/2026-12-20",
        content_sha256="sha256:" + "a" * 64, sample_count=1000,
        window_start="2026-12-01T00:00:00Z", window_end="2026-12-20T00:00:00Z",
        label_cutoff="2026-12-25T00:00:00Z", evaluation_contract_id="eval-v1",
        created_by="operator", created_at="2026-12-26T00:00:00Z",
    )
    orchestrator.register_snapshot(snapshot)
    plan = orchestrator.prepare_training_plan(
        workspace_id="default", model_id="fraud", snapshot_id="snapshot-1",
        adapter_id="cpu-tabular", candidate_version="2", config={"max_depth": 4},
        expected_model_version="1",
    )
    ledger.authorize_retraining(
        request_id="request-1", workspace_id="default", model_id="fraud",
        investigation_id="investigation-1", requested_by="requester", policy=policy,
        investigation_status="degraded", performance_status="degraded",
        labeled_samples=100, training_plan=plan,
    )
    ledger.approve_retraining(
        "request-1", workspace_id="default", approved_by="independent-approver",
        reason="approved for controlled training", policy=policy,
    )
    return event_store, ledger, controller, orchestrator, snapshot


def test_training_requires_approved_request_and_registered_immutable_dataset(tmp_path):
    event_store, ledger, controller, orchestrator, snapshot = setup_training(tmp_path)
    try:
        assert orchestrator.register_snapshot(snapshot) is False
        assert orchestrator.register_snapshot(snapshot) is False
        job_id = orchestrator.submit_job(
            job_id="job-1", workspace_id="default", retraining_request_id="request-1",
            snapshot_id="snapshot-1", adapter_id="cpu-tabular", candidate_version="2",
            idempotency_key="idempotency-1", config={"max_depth": 4},
        )
        assert job_id == "job-1"
        replay = orchestrator.submit_job(
            job_id="job-replay", workspace_id="default", retraining_request_id="request-1",
            snapshot_id="snapshot-1", adapter_id="cpu-tabular", candidate_version="2",
            idempotency_key="idempotency-1", config={"max_depth": 4},
        )
        assert replay == job_id
        with pytest.raises(TrainingError, match="approved retraining request"):
            orchestrator.submit_job(
                job_id="job-2", workspace_id="default", retraining_request_id="missing-request",
                snapshot_id="snapshot-1", adapter_id="cpu-tabular", candidate_version="3",
                idempotency_key="idempotency-2", config={},
            )
        with pytest.raises(TrainingConflictError, match="immutable"):
            orchestrator.store.register_snapshot(
                DatasetSnapshot(**{**snapshot.to_dict(), "content_sha256": "sha256:" + "b" * 64})
            )
    finally:
        orchestrator.close()
        controller.close()
        ledger.close()
        event_store.close()


def test_training_worker_publishes_candidate_but_never_promotes_it(tmp_path):
    event_store, ledger, controller, orchestrator, snapshot = setup_training(tmp_path)
    try:
        orchestrator.register_snapshot(snapshot)
        job_id = orchestrator.submit_job(
            job_id="job-1", workspace_id="default", retraining_request_id="request-1",
            snapshot_id="snapshot-1", adapter_id="cpu-tabular", candidate_version="2",
            idempotency_key="idempotency-1", config={"max_depth": 4},
        )
        result = orchestrator.run_one(worker_id="worker-1")
        assert result["job_id"] == job_id
        assert result["status"] == "succeeded"
        assert result["artifact_sha256"] == hashlib.sha256(
            b"trained-candidate:" + snapshot.content_sha256.encode()
        ).hexdigest()
        assert event_store.has_model_version(model_id="fraud", version="2")
        assert controller.has_artifact("fraud", "2")
        assert controller.current("fraud") is None
        assert orchestrator.store.verify_event_chain(job_id, workspace_id="default")
        stored = orchestrator.store.get_job(job_id, workspace_id="default")
        assert stored["result"]["dataset_snapshot_id"] == "snapshot-1"
        assert stored["result"]["mlflow_run_id"] == "run-test-1"
    finally:
        orchestrator.close()
        controller.close()
        ledger.close()
        event_store.close()


def test_training_adapter_must_be_isolated_and_network_disabled(tmp_path):
    event_store, ledger, controller, orchestrator, snapshot = setup_training(tmp_path)
    try:
        orchestrator.register_snapshot(snapshot)
        orchestrator.adapters["unsafe"] = type(
            "UnsafeAdapter", (), {
                "adapter_id": "unsafe", "version": "1", "isolation_mode": "process",
                "network_access": True, "enforces_resource_limits": False,
            },
        )()
        with pytest.raises(TrainingError, match="isolated execution contract"):
            orchestrator.submit_job(
                job_id="job-unsafe", workspace_id="default", retraining_request_id="request-1",
                snapshot_id="snapshot-1", adapter_id="unsafe", candidate_version="2",
                idempotency_key="unsafe-key", config={},
            )
        with pytest.raises(ValueError, match="credentials"):
            orchestrator.store.create_job(
                job_id="job-secret", workspace_id="default", model_id="fraud",
                retraining_request_id="request-1", snapshot_id="snapshot-1",
                adapter_id="cpu-tabular", adapter_version="1.0", candidate_version="3",
                idempotency_key="secret-key", config={"nested": {"api_token": "never-store"}},
                resource_limits=orchestrator.resource_limits,
            )
    finally:
        orchestrator.close()
        controller.close()
        ledger.close()
        event_store.close()


def test_training_worker_lease_fences_stale_worker(tmp_path):
    event_store, ledger, controller, orchestrator, snapshot = setup_training(tmp_path)
    try:
        orchestrator.register_snapshot(snapshot)
        orchestrator.submit_job(
            job_id="job-lease", workspace_id="default", retraining_request_id="request-1",
            snapshot_id="snapshot-1", adapter_id="cpu-tabular", candidate_version="2",
            idempotency_key="lease-key", config={"max_depth": 4},
        )
        first = orchestrator.store.claim_next_job(worker_id="worker-a", lease_seconds=30)
        assert first["attempt"] == 1
        orchestrator.store.db.execute(
            "UPDATE training_jobs SET lease_until='2000-01-01T00:00:00Z' WHERE job_id='job-lease'"
        )
        orchestrator.store.db.commit()
        second = orchestrator.store.claim_next_job(worker_id="worker-b", lease_seconds=30)
        assert second["attempt"] == 2
        with pytest.raises(TrainingConflictError, match="lease"):
            orchestrator.store.finish_job(
                "job-lease", workspace_id="default", worker_id="worker-a",
                error_code="stale_worker", retryable=False,
            )
        assert orchestrator.store.finish_job(
            "job-lease", workspace_id="default", worker_id="worker-b",
            error_code="adapter_failed", retryable=False,
        ) == "failed"
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            orchestrator.store.db.execute(
                "UPDATE training_job_events SET event_json='{}' WHERE job_id='job-lease'"
            )
    finally:
        orchestrator.close()
        controller.close()
        ledger.close()
        event_store.close()


def test_training_request_is_rejected_when_active_policy_changes(tmp_path):
    event_store, ledger, controller, orchestrator, snapshot = setup_training(tmp_path)
    try:
        orchestrator.register_snapshot(snapshot)
        orchestrator.retraining_policy = RetrainingPolicy(
            policy_id="production", version="2", enabled=True,
            min_labeled_samples=10, cooldown_seconds=0,
        )
        with pytest.raises(TrainingError, match="active deployment policy"):
            orchestrator.submit_job(
                job_id="job-stale-policy", workspace_id="default",
                retraining_request_id="request-1", snapshot_id="snapshot-1",
                adapter_id="cpu-tabular", candidate_version="2",
                idempotency_key="stale-policy", config={},
            )
    finally:
        orchestrator.close()
        controller.close()
        ledger.close()
        event_store.close()


def test_training_snapshot_rejects_unreproducible_or_sensitive_source_reference():
    with pytest.raises(ValueError, match="non-URL"):
        DatasetSnapshot(
            snapshot_id="snapshot-1", workspace_id="default", model_id="fraud",
            model_version="1", source_id="https://data.example/private?token=secret",
            content_sha256="sha256:" + "a" * 64, sample_count=10,
            window_start="2026-12-01T00:00:00Z", window_end="2026-12-02T00:00:00Z",
            label_cutoff="2026-12-03T00:00:00Z", evaluation_contract_id="eval-v1",
            created_by="operator", created_at="2026-12-26T00:00:00Z",
        )


def test_training_dataset_and_job_api_requires_approved_request_and_never_promotes(tmp_path):
    adapter = FakeIsolatedAdapter()
    app = create_app(
        database=str(tmp_path / "api-events.sqlite3"),
        api_key="integration-test-training-api-key-with-32-bytes",
        training_adapters={"cpu-tabular": adapter},
        training_workspace_root=str(tmp_path / "api-training-work"),
        retraining_policy_id="production",
        retraining_policy_version="1",
        retraining_policy_enabled=True,
        retraining_min_labeled_samples=10,
        retraining_cooldown_seconds=0,
    )
    policy = RetrainingPolicy(
        policy_id="production", version="1", enabled=True,
        min_labeled_samples=10, cooldown_seconds=0,
    )
    headers = {"Authorization": "Bearer integration-test-training-api-key-with-32-bytes"}
    with TestClient(app) as client:
        event_store = app.state.event_store
        event_store.register_model(
            model_id="fraud", display_name="Fraud model",
            created_at="2026-12-26T00:00:00Z", workspace_id="default",
        )
        event_store.register_model_version(
            model_id="fraud", version="1", created_at="2026-12-26T00:00:00Z",
        )
        event_store.register_evaluation_contract(
            workspace_id="default", model_id="fraud", contract_id="eval-v1",
            contract=CONTRACT, created_at="2026-12-26T00:00:00Z", created_by="operator",
        )
        snapshot_response = client.post(
            "/api/v1/training/datasets", headers=headers,
            json={
                "snapshot_id": "snapshot-api", "model_id": "fraud", "model_version": "1",
                "source_id": "warehouse/fraud/2026-12-20",
                "content_sha256": "sha256:" + "c" * 64, "sample_count": 1000,
                "window_start": "2026-12-01T00:00:00Z",
                "window_end": "2026-12-20T00:00:00Z",
                "label_cutoff": "2026-12-25T00:00:00Z",
                "evaluation_contract_id": "eval-v1",
            },
        )
        assert snapshot_response.status_code == 201
        plan = app.state.training_orchestrator.prepare_training_plan(
            workspace_id="default", model_id="fraud", snapshot_id="snapshot-api",
            adapter_id="cpu-tabular", candidate_version="2", config={"max_depth": 4},
            expected_model_version="1",
        )
        app.state.lifecycle_ledger.authorize_retraining(
            request_id="request-1", workspace_id="default", model_id="fraud",
            investigation_id="investigation-1", requested_by="requester", policy=policy,
            investigation_status="degraded", performance_status="degraded",
            labeled_samples=100, training_plan=plan,
        )
        app.state.lifecycle_ledger.approve_retraining(
            "request-1", workspace_id="default", approved_by="independent-approver",
            reason="approved after evidence review", policy=policy,
        )
        submitted = client.post(
            "/api/v1/lifecycle/retraining/request-1/jobs", headers=headers,
            json={
                "snapshot_id": "snapshot-api", "adapter_id": "cpu-tabular",
                "candidate_version": "2", "idempotency_key": "api-job-1",
                "config": {"max_depth": 4},
            },
        )
        assert submitted.status_code == 202
        job_id = submitted.json()["job_id"]
        assert client.get(f"/api/v1/training/jobs/{job_id}", headers=headers).json()["status"] == "queued"
        completed = app.state.training_orchestrator.run_one(worker_id="api-test-worker")
        assert completed["status"] == "succeeded"
        fetched = client.get(f"/api/v1/training/jobs/{job_id}", headers=headers)
        assert fetched.status_code == 200
        assert fetched.json()["result"]["dataset_snapshot_id"] == "snapshot-api"
        controller = app.state.deployment_controller_for("default")
        assert controller.has_artifact("fraud", "2")
        assert controller.current("fraud") is None


def test_create_app_uses_configured_persistent_database_path(tmp_path, monkeypatch):
    database = tmp_path / "persistent" / "modelguard.sqlite3"
    database.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MODELGUARD_DATABASE", str(database))
    monkeypatch.delenv("MODELGUARD_TRAINING_ADAPTER_FACTORY", raising=False)
    app = create_app(api_key="integration-test-database-key-with-32-bytes", training_adapters={})
    with TestClient(app):
        assert Path(app.state.event_store._database_path).resolve() == database.resolve()
        assert Path(str(database) + ".lifecycle").exists()
        assert app.state.training_orchestrator is not None
