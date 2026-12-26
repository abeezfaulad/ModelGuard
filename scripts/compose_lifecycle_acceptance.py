"""Live Docker Compose lifecycle acceptance: ingestion -> signed evaluation -> rollback."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import secrets
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from modelguard.attestation import canonical_attestation_message


def prepare(env_file: Path, keys_file: Path) -> None:
    evaluator = Ed25519PrivateKey.generate()
    canary = Ed25519PrivateKey.generate()
    def public(key):
        return base64.b64encode(key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )).decode("ascii")
    def private(key):
        return base64.b64encode(key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )).decode("ascii")
    api_key = secrets.token_urlsafe(48)
    env_file.write_text(
        "MODELGUARD_API_KEY='" + api_key + "'\n"
        "MODELGUARD_CONSOLE_PORT=3000\n"
        "MODELGUARD_DEPLOYMENT_ROOT=/data/deployments\n"
        "MODELGUARD_RETRAINING_POLICY_ID=compose-acceptance\n"
        "MODELGUARD_RETRAINING_POLICY_VERSION=1\n"
        "MODELGUARD_RETRAINING_ENABLED=true\n"
        "MODELGUARD_RETRAINING_MIN_LABELED_SAMPLES=4\n"
        "MODELGUARD_RETRAINING_COOLDOWN_SECONDS=0\n"
        "MODELGUARD_EVALUATION_TRUSTED_KEYS_JSON='"
        + json.dumps({"default": {"compose-evaluator": public(evaluator)}}, separators=(",", ":"))
        + "'\nMODELGUARD_CANARY_TRUSTED_KEYS_JSON='"
        + json.dumps({"default": {"compose-canary": public(canary)}}, separators=(",", ":"))
        + "'\n",
        encoding="utf-8",
    )
    keys_file.write_text(json.dumps({
        "api_key": api_key,
        "evaluator_private": private(evaluator),
        "canary_private": private(canary),
    }), encoding="utf-8")


def request(base: str, api_key: str, method: str, path: str, body=None, raw=None):
    headers = {"Authorization": f"Bearer {api_key}"}
    data = raw
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, separators=(",", ":")).encode()
    if raw is not None:
        headers["Content-Type"] = "application/octet-stream"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            payload = response.read()
            return response.status, json.loads(payload) if payload else {}
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {payload}") from exc


def run(base: str, keys_file: Path) -> None:
    keys = json.loads(keys_file.read_text(encoding="utf-8"))
    api_key = keys["api_key"]
    evaluator = Ed25519PrivateKey.from_private_bytes(base64.b64decode(keys["evaluator_private"]))
    canary_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(keys["canary_private"]))

    status, health = request(base, api_key, "GET", "/health")
    assert status == 200 and health.get("status") == "ok", health

    request(base, api_key, "POST", "/api/v1/models", {
        "model_id": "risk", "display_name": "Compose acceptance risk model",
    })
    request(base, api_key, "POST", "/api/v1/models/risk/versions", {"version": "1"})
    request(base, api_key, "POST", "/api/v1/models/risk/versions", {"version": "2"})
    contract = {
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
            "protocol_version": "v1",
            "exclusions_fingerprint": "sha256:" + "5" * 64,
            "aggregation": "per_observation",
        },
    }
    _, registered = request(
        base, api_key, "POST", "/api/v1/models/risk/evaluation-contracts",
        {"contract_id": "eval-v1", "contract": contract},
    )
    contract_fingerprint = registered["fingerprint"]

    # Exercise the monitoring/investigation and retraining-authorization path
    # independently of candidate promotion. Drift/performance evidence is
    # recomputed by the service from persisted predictions, labels and operations.
    investigation_policy = {
        "policy_id": "compose-investigation-v1",
        "policy_version": "1",
        "min_labeled_samples": 4,
        "min_operational_events": 1,
        "min_drift_samples": 1,
        "drift_warning_psi": 0.1,
        "drift_critical_psi": 0.25,
        "failure_rate_warning": 0.05,
        "failure_rate_critical": 0.2,
        "max_p95_latency_ms": 1000,
        "classification_min_accuracy": 0.9,
    }
    request(base, api_key, "POST",
            "/api/v1/models/risk/versions/1/investigation-policies",
            investigation_policy)
    baseline_features = {
        "amount": {"kind": "numeric", "edges": [0, 10, 20], "counts": [50, 50]},
    }
    request(base, api_key, "POST",
            "/api/v1/models/risk/versions/1/reference-profiles",
            {"profile_id": "compose-baseline", "features": baseline_features})
    for index, (prediction, label) in enumerate(zip([1, 0, 1, 0], [0, 1, 0, 1])):
        prediction_id = f"investigation-prediction-{index}"
        request(base, api_key, "POST", "/api/v1/predictions", {
            "event_id": f"investigation-event-{index}",
            "model_id": "risk", "model_version": "1",
            "prediction_id": prediction_id,
            "occurred_at": f"2026-12-14T10:0{index}:00Z",
            "prediction": prediction, "evaluation_contract_id": "eval-v1",
        })
        request(base, api_key, "POST", "/api/v1/labels", {
            "model_id": "risk", "prediction_id": prediction_id,
            "label": label, "observed_at": f"2026-12-15T10:0{index}:00Z",
        })
    request(base, api_key, "POST", "/api/v1/operational-events", {
        "event_id": "investigation-operation",
        "model_id": "risk", "model_version": "1",
        "component": "inference", "status": "ok",
        "occurred_at": "2026-12-14T11:00:00Z", "latency_ms": 30,
    })
    _, investigation = request(
        base, api_key, "POST", "/api/v1/investigations/evaluate", {
            "investigation_id": "compose-degraded-investigation",
            "model_id": "risk", "model_version": "1",
            "policy_id": "compose-investigation-v1", "policy_version": "1",
            "profile_id": "compose-baseline", "contract_id": "eval-v1",
            "performance_kind": "classification",
            "window_start": "2026-12-14T00:00:00Z",
            "window_end": "2026-12-15T00:00:00Z",
            "labels_as_of": "2026-12-16T00:00:00Z",
            "current_features": baseline_features,
        },
    )
    assert investigation["status"] == "degraded", investigation
    _, retraining = request(
        base, api_key, "POST", "/api/v1/lifecycle/retraining/authorize", {
            "request_id": "compose-retraining-request",
            "model_id": "risk", "model_version": "1",
            "investigation_id": "compose-degraded-investigation",
            "policy_id": "compose-acceptance", "policy_version": "1",
            "enabled": True, "min_labeled_samples": 4, "cooldown_seconds": 0,
        },
    )
    assert retraining["status"] == "eligible_for_approval", retraining
    _, approver_credential = request(
        base, api_key, "POST", "/api/v1/security/api-keys", {"role": "admin"},
    )
    approver_key = approver_credential["api_key"]
    request(
        base, approver_key, "POST",
        "/api/v1/lifecycle/retraining/compose-retraining-request/approve",
        {"reason": "clean Compose acceptance: independent approver reviewed persisted degraded evidence"},
    )

    artifact_digests = {}
    for version, content in (
        ("1", b"compose-incumbent-artifact"),
        ("2", b"compose-candidate-artifact"),
    ):
        _, uploaded = request(
            base, api_key, "POST",
            f"/api/v1/models/risk/versions/{version}/artifact", raw=content,
        )
        artifact_digests[version] = uploaded["sha256"]

    # The fixture begins with v1 already serving. Seed only that pre-existing
    # pointer; every candidate operation below uses the public authenticated API.
    workspace_digest = hashlib.sha256(b"default").hexdigest()[:16]
    model_digest = hashlib.sha256(b"risk").hexdigest()[:24]
    deployment_model = f"{workspace_digest}-{model_digest}"
    database = sqlite3.connect("/data/deployments/deployments.sqlite3", timeout=5)
    try:
        database.execute(
            "INSERT INTO deployments(model_id,current_version,rollback_version) VALUES(?,?,?)",
            (deployment_model, "1", None),
        )
        database.execute(
            "INSERT INTO deployment_audit(model_id,action,from_version,to_version,actor,reason) "
            "VALUES(?,?,?,?,?,?)",
            (deployment_model, "bootstrap", None, "1", "compose-fixture", "pre-existing incumbent"),
        )
        database.commit()
    finally:
        database.close()

    members = ["sha256:" + f"{index + 1:064x}" for index in range(4)]
    window_start = "2026-12-11T00:00:00Z"
    window_end = "2026-12-12T00:00:00Z"
    labels_as_of = "2026-12-13T00:00:00Z"
    evaluator_version = "1.0.0"
    evaluator_image = "sha256:" + "a" * 64

    def create_run(version: str, run_id: str, predictions: list[int]) -> None:
        for index, prediction in enumerate(predictions):
            occurred = f"2026-12-11T10:0{index}:00Z"
            observed = f"2026-12-12T10:0{index}:00Z"
            prediction_id = f"{version}-prediction-{index}"
            request(base, api_key, "POST", "/api/v1/predictions", {
                "event_id": f"{version}-event-{index}",
                "model_id": "risk", "model_version": version,
                "prediction_id": prediction_id, "occurred_at": occurred,
                "prediction": prediction, "evaluation_contract_id": "eval-v1",
                "cohort_member_fingerprint": members[index],
            })
            request(base, api_key, "POST", "/api/v1/labels", {
                "model_id": "risk", "prediction_id": prediction_id,
                "label": 0, "observed_at": observed,
            })
        # Build the signature from the actual persisted rows, including the
        # globally allocated label_revision IDs, rather than guessing metadata.
        connection = sqlite3.connect("file:/data/modelguard.db?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT p.event_id,p.prediction_id,p.occurred_at,l.revision_id AS label_revision,"
                "l.observed_at AS label_observed_at,p.prediction_json,l.label_json,"
                "p.contract_fingerprint,p.cohort_member_fingerprint "
                "FROM prediction_events p JOIN label_revisions l ON l.event_id=p.event_id "
                "WHERE p.model_id=? AND p.model_version=? AND p.occurred_at>=? AND p.occurred_at<? "
                "AND l.observed_at<=? ORDER BY p.occurred_at,p.event_id",
                ("risk", version, window_start, window_end, labels_as_of),
            ).fetchall()
        finally:
            connection.close()
        assert len(rows) == 4, f"persisted cohort unexpectedly contains {len(rows)} rows"
        snapshot = [{
            "event_id": row["event_id"],
            "prediction_id": row["prediction_id"],
            "occurred_at": row["occurred_at"],
            "label_revision": row["label_revision"],
            "label_observed_at": row["label_observed_at"],
            "prediction": json.loads(row["prediction_json"]),
            "label": json.loads(row["label_json"]),
            "contract_fingerprint": row["contract_fingerprint"],
            "cohort_member_fingerprint": row["cohort_member_fingerprint"],
        } for row in rows]
        snapshot_fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
        cohort_fingerprint = "sha256:" + hashlib.sha256(
            json.dumps(sorted(members), separators=(",", ":")).encode()
        ).hexdigest()
        fields = {
            "schema_version": 1, "workspace_id": "default", "model_id": "risk",
            "model_version": version, "run_id": run_id,
            "contract_fingerprint": contract_fingerprint,
            "performance_kind": "classification",
            "window_start": window_start, "window_end": window_end,
            "labels_as_of": labels_as_of, "sample_count": 4,
            "snapshot_fingerprint": snapshot_fingerprint,
            "cohort_fingerprint": cohort_fingerprint,
            "model_artifact_sha256": artifact_digests[version],
            "evaluator_version": evaluator_version,
            "evaluator_image_digest": evaluator_image,
        }
        signature = base64.b64encode(
            evaluator.sign(canonical_attestation_message(fields))
        ).decode("ascii")
        _, created = request(base, api_key, "POST", "/api/v1/models/risk/evaluation-runs", {
            "run_id": run_id, "model_version": version, "contract_id": "eval-v1",
            "performance_kind": "classification",
            "window_start": window_start, "window_end": window_end,
            "labels_as_of": labels_as_of, "minimum_sample_size": 4,
            "execution_attestation": {
                "key_id": "compose-evaluator", "signature": signature,
                "evaluator_version": evaluator_version,
                "evaluator_image_digest": evaluator_image,
            },
        })
        assert created["run"]["execution_attestation_verified"] is True

    create_run("1", "compose-incumbent-run", [1, 0, 1, 0])
    create_run("2", "compose-candidate-run", [0, 0, 0, 0])
    _, validation = request(
        base, api_key, "POST", "/api/v1/lifecycle/candidates/validate", {
            "candidate_id": "compose-risk-v2",
            "model_id": "risk",
            "incumbent_run_id": "compose-incumbent-run",
            "candidate_run_id": "compose-candidate-run",
            "constraints": {"accuracy": {"minimum": 0.9, "max_regression": 0.05}},
            "minimum_sample_size": 4, "temporal_policy": "independent_pairs",
            "confidence": 0.95, "bootstrap_resamples": 1000,
        },
    )
    assert validation["status"] == "approved", validation

    canary_end = datetime.now(timezone.utc).replace(microsecond=0)
    canary_start = canary_end - timedelta(minutes=5)
    canary_start_text = canary_start.isoformat().replace("+00:00", "Z")
    canary_end_text = canary_end.isoformat().replace("+00:00", "Z")
    canary_fields = {
        "schema_version": 1, "workspace_id": "default",
        "deployment_id": "compose-risk-v2-canary",
        "model_id": "risk", "model_version": "2",
        "window_start": canary_start_text, "window_end": canary_end_text,
        "requests": 200, "errors": 0, "p95_latency_ms": 50.0, "regression": 0.0,
        "minimum_requests": 100, "maximum_error_rate": 0.02,
        "maximum_p95_latency_ms": 200.0, "maximum_regression": 0.05,
        "agent_version": "1.0.0", "agent_image_digest": "sha256:" + "b" * 64,
        "artifact_sha256": artifact_digests["2"],
    }
    canary_signature = base64.b64encode(
        canary_key.sign(canonical_attestation_message(canary_fields))
    ).decode("ascii")
    _, canary = request(base, api_key, "POST", "/api/v1/lifecycle/canary/check", {
        "deployment_id": "compose-risk-v2-canary", "model_id": "risk",
        "model_version": "2", "window_start": canary_start_text,
        "window_end": canary_end_text, "minimum_requests": 100,
        "maximum_error_rate": 0.02, "maximum_p95_latency_ms": 200,
        "maximum_regression": 0.05, "requests": 200, "errors": 0,
        "p95_latency_ms": 50, "regression": 0,
        "telemetry_attestation": {
            "key_id": "compose-canary", "signature": canary_signature,
            "agent_version": "1.0.0", "agent_image_digest": canary_fields["agent_image_digest"],
        },
    })
    assert canary["status"] == "passed" and canary["telemetry_attestation_verified"] is True

    _, approval = request(base, api_key, "POST", "/api/v1/lifecycle/deployments/approve", {
        "candidate_id": "compose-risk-v2", "model_id": "risk",
        "model_version": "2", "canary_deployment_id": "compose-risk-v2-canary",
        "reason": "clean Compose acceptance: trusted evaluation and canary passed",
    })
    _, promoted = request(base, api_key, "POST", "/api/v1/lifecycle/deployments/promote", {
        "model_id": "risk", "model_version": "2",
        "approval_id": approval["approval_id"],
    })
    assert promoted["model_version"] == "2" and promoted["serving_runtime_changed"] is False

    _, state = request(base, api_key, "GET", "/api/v1/lifecycle/deployments/risk")
    assert state["current"]["version"] == "2"
    _, rolled_back = request(
        base, api_key, "POST", "/api/v1/lifecycle/deployments/risk/rollback",
        {"reason": "clean Compose acceptance: verify checksum-protected rollback"},
    )
    assert rolled_back["model_version"] == "1" and rolled_back["serving_runtime_changed"] is False
    _, restored = request(base, api_key, "GET", "/api/v1/lifecycle/deployments/risk")
    assert restored["current"]["version"] == "1"
    _, audit = request(base, api_key, "GET", "/api/v1/lifecycle/deployments/risk/audit")
    actions = {item["action"] for item in audit["events"]}
    assert {"validate", "canary", "approve", "promote", "rollback"} <= actions
    _, event_audit = request(base, api_key, "GET", "/api/v1/audit/verify")
    _, lifecycle_audit = request(base, api_key, "GET", "/api/v1/lifecycle/audit/verify")
    assert event_audit["valid"] is True and lifecycle_audit["valid"] is True
    print(json.dumps({
        "status": "passed",
        "workflow": [
            "model_and_contract_registration", "artifact_registration",
            "prediction_and_label_ingestion", "signed_evaluation_runs",
            "paired_candidate_validation", "signed_canary", "explicit_approval",
            "promotion", "rollback", "audit_verification",
        ],
        "serving_runtime_changed": False,
    }, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--keys-file", type=Path, default=Path("/tmp/modelguard-compose-keys.json"))
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    if args.prepare:
        prepare(args.env_file, args.keys_file)
    elif args.run:
        run(args.base_url, args.keys_file)
    else:
        parser.error("choose --prepare or --run")


if __name__ == "__main__":
    main()
