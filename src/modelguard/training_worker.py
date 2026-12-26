"""Standalone worker entrypoint for operator-registered isolated training adapters."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import socket
import time
from hashlib import sha256
from pathlib import Path
from typing import Any

from modelguard.deployment import DeploymentController
from modelguard.lifecycle import LifecycleLedger, RetrainingPolicy
from modelguard.storage import SQLiteEventStore
from modelguard.training import (
    MLflowTracker, TrainingOrchestrator, TrainingResourceLimits, load_training_adapter,
)


def _policy_from_environment() -> RetrainingPolicy:
    enabled = os.environ.get("MODELGUARD_RETRAINING_ENABLED", "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise ValueError("MODELGUARD_RETRAINING_ENABLED must be true or false")
    return RetrainingPolicy(
        policy_id=os.environ.get("MODELGUARD_RETRAINING_POLICY_ID", "deployment-managed"),
        version=os.environ.get("MODELGUARD_RETRAINING_POLICY_VERSION", "1"),
        enabled=enabled == "true",
        min_labeled_samples=int(os.environ.get("MODELGUARD_RETRAINING_MIN_LABELED_SAMPLES", "30")),
        cooldown_seconds=int(os.environ.get("MODELGUARD_RETRAINING_COOLDOWN_SECONDS", "86400")),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run ModelGuard's isolated training job worker")
    parser.add_argument("--once", action="store_true", help="claim at most one queued job and exit")
    parser.add_argument("--poll-seconds", type=int, default=5)
    args = parser.parse_args(argv)
    if not 1 <= args.poll_seconds <= 300:
        parser.error("--poll-seconds must be between 1 and 300")

    factory_spec = os.environ.get("MODELGUARD_TRAINING_ADAPTER_FACTORY", "")
    if not factory_spec:
        parser.error("MODELGUARD_TRAINING_ADAPTER_FACTORY is required")
    adapter = load_training_adapter(factory_spec)

    database = os.environ.get("MODELGUARD_DATABASE", "modelguard.db")
    lifecycle_database = f"{database}.lifecycle"
    deployment_root = os.environ.get("MODELGUARD_DEPLOYMENT_ROOT") or f"{database}.deployments"
    workspace_root = os.environ.get("MODELGUARD_TRAINING_WORK_ROOT") or str(
        Path(database).expanduser().resolve().parent / "training-work"
    )
    resource_limits = TrainingResourceLimits(
        cpu_cores=int(os.environ.get("MODELGUARD_TRAINING_CPU_CORES", "1")),
        memory_mb=int(os.environ.get("MODELGUARD_TRAINING_MEMORY_MB", "2048")),
        timeout_seconds=int(os.environ.get("MODELGUARD_TRAINING_TIMEOUT_SECONDS", "1800")),
        max_attempts=int(os.environ.get("MODELGUARD_TRAINING_MAX_ATTEMPTS", "2")),
        max_artifact_bytes=int(os.environ.get("MODELGUARD_TRAINING_MAX_ARTIFACT_BYTES", str(1024 * 1024 * 1024))),
        network_access=False,
    )

    event_store = SQLiteEventStore(database)
    lifecycle_ledger = LifecycleLedger(lifecycle_database)
    controllers: dict[str, DeploymentController] = {}

    def controller_for(workspace_id: str) -> DeploymentController:
        controller = controllers.get(workspace_id)
        if controller is None:
            workspace_digest = sha256(workspace_id.encode("utf-8")).hexdigest()
            controller = DeploymentController(
                os.path.join(deployment_root, "workspaces", workspace_digest)
            )
            controllers[workspace_id] = controller
        return controller

    mlflow_enabled = os.environ.get("MODELGUARD_MLFLOW_ENABLED", "false").strip().lower()
    if mlflow_enabled not in {"true", "false"}:
        raise ValueError("MODELGUARD_MLFLOW_ENABLED must be true or false")
    mlflow_tracker = None
    if mlflow_enabled == "true":
        mlflow_tracker = MLflowTracker(
            tracking_uri=os.environ.get("MODELGUARD_MLFLOW_TRACKING_URI") or None,
            experiment_name=os.environ.get("MODELGUARD_MLFLOW_EXPERIMENT", "ModelGuard Retraining"),
        )

    orchestrator = TrainingOrchestrator(
        event_store=event_store, lifecycle_ledger=lifecycle_ledger,
        deployment_controller_for=controller_for,
        adapters={adapter.adapter_id: adapter},
        workspace_root=workspace_root,
        retraining_policy=_policy_from_environment(),
        resource_limits=resource_limits, mlflow_tracker=mlflow_tracker,
    )
    worker_id = os.environ.get(
        "MODELGUARD_TRAINING_WORKER_ID", f"worker-{socket.gethostname()}",
    )
    try:
        while True:
            job = orchestrator.run_one(worker_id=worker_id)
            if job is not None:
                print(json.dumps({
                    "job_id": job["job_id"], "status": job["status"],
                    "artifact_sha256": job["artifact_sha256"],
                    "error_code": job["error_code"],
                }, sort_keys=True))
            if args.once:
                return 0
            if job is None or job["status"] == "queued":
                time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        return 0
    finally:
        orchestrator.close()
        lifecycle_ledger.close()
        for controller in controllers.values():
            controller.close()
        event_store.close()


if __name__ == "__main__":
    raise SystemExit(main())
