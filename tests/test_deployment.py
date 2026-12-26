import pytest
from modelguard.deployment import DeploymentController, DeploymentError
from modelguard.validation import MetricConstraint


def _canary(controller, version, deployment_id, *, errors=0, latency=50):
    return controller.record_canary(
        "fraud", version, deployment_id=deployment_id, checked_by="monitor",
        requests=200, errors=errors, p95_latency_ms=latency, regression=0.01,
        minimum_requests=100, maximum_error_rate=0.02,
        maximum_p95_latency_ms=200, maximum_regression=0.05,
    )


def _validate(controller, model_id, version):
    return controller.validate_candidate(
        model_id, version, incumbent_metrics={"f1": 0.90},
        candidate_metrics={"f1": 0.92},
        constraints={"f1": MetricConstraint(minimum=0.85, max_regression=0.01)},
        baseline_sample_size=500, candidate_sample_size=500, minimum_sample_size=100,
        validated_by="validator",
    )


def _approve(controller, version, deployment_id):
    return controller.approve_candidate(
        "fraud", version, canary_deployment_id=deployment_id,
        approved_by="release-manager",
        reason="candidate and canary evidence reviewed",
    )


def test_promotion_requires_approval_and_rollback_restores_exact_artifact(tmp_path):
    source1=tmp_path/"v1.bin"; source1.write_bytes(b"incumbent-artifact")
    source2=tmp_path/"v2.bin"; source2.write_bytes(b"candidate-artifact")
    controller=DeploymentController(tmp_path/"mg")
    digest1=controller.register_artifact("fraud","1.0",source1,config={"threshold":0.7})
    digest2=controller.register_artifact("fraud","2.0",source2,config={"threshold":0.8})

    def authorize_and_promote(version, canary_id, run_ids):
        controller.record_verified_candidate_validation(
            "fraud", version, status="approved", reasons=(),
            comparisons={"accuracy":{"incumbent":0.9,"candidate":0.95}},
            evidence_refs=run_ids, validated_by="validator",
        )
        controller.record_canary(
            "fraud", version, deployment_id=canary_id, checked_by="telemetry-agent",
            requests=200, errors=0, p95_latency_ms=50, regression=0.01,
            minimum_requests=100, maximum_error_rate=0.02,
            maximum_p95_latency_ms=200, maximum_regression=0.05,
            attestation_fingerprint="sha256:" + ("a" if version=="1.0" else "b") * 64,
            window_start="2026-12-11T00:00:00Z",
            window_end="2026-12-11T01:00:00Z",
        )
        approval = controller.approve_candidate(
            "fraud", version, canary_deployment_id=canary_id,
            approved_by="release-manager", reason="trusted evidence reviewed",
        )
        return controller.promote("fraud", version, approval_id=approval)

    first = authorize_and_promote("1.0", "canary-1", ("incumbent-a", "candidate-a"))
    assert first == {"model_id":"fraud","current_version":"1.0","rollback_version":None}
    second = authorize_and_promote("2.0", "canary-2", ("incumbent-b", "candidate-b"))
    assert second == {"model_id":"fraud","current_version":"2.0","rollback_version":"1.0"}
    assert controller.current("fraud")["sha256"] == digest2

    restored = controller.rollback(
        "fraud", approved_by="release-manager", reason="verified post-promotion regression",
    )
    assert restored == {"model_id":"fraud","current_version":"1.0","rollback_version":"2.0"}
    assert controller.current("fraud")["sha256"] == digest1

def test_failed_or_inconclusive_canary_blocks_approval(tmp_path):
    artifact=tmp_path/"candidate.bin"; artifact.write_bytes(b"candidate")
    controller=DeploymentController(tmp_path/"mg")
    controller.register_artifact("fraud","2.0",artifact)
    _validate(controller,"fraud","2.0")
    failed=controller.record_canary(
        "fraud","2.0",deployment_id="bad-canary",checked_by="monitor",
        requests=200,errors=10,p95_latency_ms=250,regression=0.1,
        minimum_requests=100,maximum_error_rate=0.02,
        maximum_p95_latency_ms=200,maximum_regression=0.05,
    )
    assert failed["status"]=="failed"
    with pytest.raises(DeploymentError):
        _approve(controller,"2.0","bad-canary")
    inconclusive=controller.record_canary(
        "fraud","2.0",deployment_id="small-canary",checked_by="monitor",
        requests=10,errors=0,p95_latency_ms=10,regression=0,
        minimum_requests=100,maximum_error_rate=0.02,
        maximum_p95_latency_ms=200,maximum_regression=0.05,
    )
    assert inconclusive["status"]=="inconclusive"
    with pytest.raises(DeploymentError):
        _approve(controller,"2.0","small-canary")


def test_artifact_versions_are_immutable(tmp_path):
    a=tmp_path/"a"; a.write_bytes(b"a")
    b=tmp_path/"b"; b.write_bytes(b"b")
    c=DeploymentController(tmp_path/"mg")
    c.register_artifact("m","v1",a)
    with pytest.raises(DeploymentError):
        c.register_artifact("m","v1",b)


def test_unverified_evaluation_blocks_local_approval_even_with_healthy_canary(tmp_path):
    artifact=tmp_path/"a"; artifact.write_bytes(b"artifact")
    c=DeploymentController(tmp_path/"mg")
    c.register_artifact("m","v1",artifact)
    validation=c.validate_candidate(
        "m","v1",incumbent_metrics={"f1":0.9},candidate_metrics={"f1":0.92},
        constraints={"f1":MetricConstraint(minimum=0.8)},
        baseline_sample_size=100,candidate_sample_size=100,minimum_sample_size=10,validated_by="validator",
    )
    assert validation["status"] == "inconclusive"
    canary=c.record_canary(
        "m","v1",deployment_id="deploy-v1",checked_by="monitor",
        requests=100,errors=0,p95_latency_ms=20,regression=0,
        minimum_requests=10,maximum_error_rate=0.1,
        maximum_p95_latency_ms=100,maximum_regression=0.1,
    )
    assert canary["status"]=="passed"
    with pytest.raises(DeploymentError):
        c.approve_candidate(
            "m","v1",canary_deployment_id="deploy-v1",
            approved_by="reviewer",reason="approved",
        )


def test_canary_evidence_is_immutable_after_recording(tmp_path):
    artifact=tmp_path/"candidate.bin"; artifact.write_bytes(b"candidate")
    controller=DeploymentController(tmp_path/"mg")
    controller.register_artifact("fraud","2.0",artifact)
    controller.record_canary(
        "fraud","2.0",deployment_id="immutable-canary",checked_by="monitor",
        requests=200,errors=0,p95_latency_ms=50,regression=0,
        minimum_requests=100,maximum_error_rate=0.02,
        maximum_p95_latency_ms=200,maximum_regression=0.05,
    )
    with pytest.raises(DeploymentError):
        controller.record_canary(
            "fraud","2.0",deployment_id="immutable-canary",checked_by="monitor",
            requests=200,errors=20,p95_latency_ms=300,regression=0.2,
            minimum_requests=100,maximum_error_rate=0.02,
            maximum_p95_latency_ms=200,maximum_regression=0.05,
        )

def test_local_promotion_requires_signed_canary_and_trusted_run_ids(tmp_path):
    artifact = tmp_path / "candidate.bin"
    artifact.write_bytes(b"candidate")
    controller = DeploymentController(tmp_path / "signed-deployment")
    controller.register_artifact("workspace-model", "v2", artifact)
    controller.record_verified_candidate_validation(
        "workspace-model", "v2", status="approved", reasons=(),
        comparisons={"accuracy": {"incumbent": 0.5, "candidate": 1.0}},
        evidence_refs=("incumbent-run", "candidate-run"), validated_by="validator",
    )
    controller.record_canary(
        "workspace-model", "v2", deployment_id="unsigned-canary", checked_by="monitor",
        requests=200, errors=0, p95_latency_ms=50, regression=0,
        minimum_requests=100, maximum_error_rate=0.02,
        maximum_p95_latency_ms=200, maximum_regression=0.05,
    )
    with pytest.raises(DeploymentError, match="signed canary telemetry"):
        controller.approve_candidate(
            "workspace-model", "v2", canary_deployment_id="unsigned-canary",
            approved_by="release-manager", reason="candidate reviewed",
        )

    controller.record_canary(
        "workspace-model", "v2", deployment_id="signed-canary", checked_by="monitor",
        requests=200, errors=0, p95_latency_ms=50, regression=0,
        minimum_requests=100, maximum_error_rate=0.02,
        maximum_p95_latency_ms=200, maximum_regression=0.05,
        attestation_fingerprint="sha256:" + "c" * 64,
        window_start="2026-12-11T00:00:00Z",
        window_end="2026-12-11T01:00:00Z",
    )
    approval = controller.approve_candidate(
        "workspace-model", "v2", canary_deployment_id="signed-canary",
        approved_by="release-manager", reason="trusted evaluation and canary passed",
    )
    promoted = controller.promote("workspace-model", "v2", approval_id=approval)
    assert promoted["current_version"] == "v2"
    assert promoted["rollback_version"] is None



def test_artifact_path_escape_is_rejected_even_with_matching_database_row(tmp_path):
    artifact = tmp_path / "candidate.bin"
    artifact.write_bytes(b"candidate")
    controller = DeploymentController(tmp_path / "deployment")
    try:
        controller.register_artifact("risk", "v1", artifact)
        controller.db.execute(
            "UPDATE artifacts SET path=? WHERE model_id=? AND version=?",
            ("../../outside.bin", "risk", "v1"),
        )
        controller.db.commit()
        with pytest.raises(DeploymentError, match="escapes the deployment root"):
            controller.artifact_digest("risk", "v1")
        with pytest.raises(DeploymentError, match="escapes the deployment root"):
            controller.has_artifact("risk", "v1")
    finally:
        controller.close()
