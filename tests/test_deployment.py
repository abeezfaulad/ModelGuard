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
    h1=controller.register_artifact("fraud","1.0",source1,config={"threshold":0.7})
    h2=controller.register_artifact("fraud","2.0",source2,config={"threshold":0.8})
    with pytest.raises(DeploymentError):
        controller.promote("fraud","1.0",approval_id="missing")
    assert _validate(controller,"fraud","1.0")["status"]=="approved"
    assert _canary(controller,"1.0","canary-1")["status"]=="passed"
    approval1=_approve(controller,"1.0","canary-1")
    controller.promote("fraud","1.0",approval_id=approval1)
    assert controller.current("fraud")["sha256"]==h1
    assert _validate(controller,"fraud","2.0")["status"]=="approved"
    assert _canary(controller,"2.0","canary-2")["status"]=="passed"
    approval2=_approve(controller,"2.0","canary-2")
    controller.promote("fraud","2.0",approval_id=approval2)
    assert controller.current("fraud")["sha256"]==h2
    with pytest.raises(DeploymentError):
        controller.promote("fraud","2.0",approval_id=approval2)
    controller.rollback("fraud",approved_by="release-manager")
    restored=controller.current("fraud")
    assert restored["version"]=="1.0" and restored["sha256"]==h1
    assert restored["config"]=={"threshold":0.7}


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


def test_checksum_tampering_blocks_current_and_rollback(tmp_path):
    a=tmp_path/"a"; a.write_bytes(b"artifact")
    c=DeploymentController(tmp_path/"mg")
    c.register_artifact("m","v1",a)
    c.validate_candidate(
        "m","v1",incumbent_metrics={"f1":0.9},candidate_metrics={"f1":0.92},
        constraints={"f1":MetricConstraint(minimum=0.8)},
        baseline_sample_size=100,candidate_sample_size=100,minimum_sample_size=10,validated_by="validator",
    )
    canary=c.record_canary(
        "m","v1",deployment_id="deploy-v1",checked_by="monitor",
        requests=100,errors=0,p95_latency_ms=20,regression=0,
        minimum_requests=10,maximum_error_rate=0.1,
        maximum_p95_latency_ms=100,maximum_regression=0.1,
    )
    assert canary["status"]=="passed"
    approval=c.approve_candidate(
        "m","v1",canary_deployment_id="deploy-v1",
        approved_by="reviewer",reason="approved",
    )
    c.promote("m","v1",approval_id=approval)
    deployed=c.current("m")
    with open(deployed["artifact_path"],"wb") as f: f.write(b"tampered")
    with pytest.raises(DeploymentError): c.current("m")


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
