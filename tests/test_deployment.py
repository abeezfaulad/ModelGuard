import pytest
from modelguard.deployment import DeploymentController, DeploymentError


def test_promotion_requires_approval_and_rollback_restores_exact_artifact(tmp_path):
    source1=tmp_path/"v1.bin"; source1.write_bytes(b"incumbent-artifact")
    source2=tmp_path/"v2.bin"; source2.write_bytes(b"candidate-artifact")
    controller=DeploymentController(tmp_path/"mg")
    h1=controller.register_artifact("fraud","1.0",source1,config={"threshold":0.7})
    h2=controller.register_artifact("fraud","2.0",source2,config={"threshold":0.8})
    with pytest.raises(DeploymentError):
        controller.promote("fraud","1.0",validation_status="rejected",approved_by="operator")
    controller.promote("fraud","1.0",validation_status="approved",approved_by="operator")
    assert controller.current("fraud")["sha256"]==h1
    controller.promote("fraud","2.0",validation_status="approved",approved_by="operator")
    assert controller.current("fraud")["sha256"]==h2
    controller.rollback("fraud",approved_by="operator")
    restored=controller.current("fraud")
    assert restored["version"]=="1.0" and restored["sha256"]==h1
    assert restored["config"]=={"threshold":0.7}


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
    c.promote("m","v1",validation_status="approved",approved_by="reviewer")
    deployed=c.current("m")
    with open(deployed["artifact_path"],"wb") as f: f.write(b"tampered")
    with pytest.raises(DeploymentError): c.current("m")
