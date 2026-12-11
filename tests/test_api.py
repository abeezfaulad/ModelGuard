import pytest
pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient
from modelguard.api import create_app

def test_prediction_ingestion_and_delayed_label(tmp_path):
 client=TestClient(create_app(str(tmp_path/"events.db"),api_key="test-secret")); h={"Authorization":"Bearer test-secret"}
 event={"event_id":"evt-1","model_id":"fraud","model_version":"1","prediction_id":"pred-1","occurred_at":"2026-12-11T10:00:00Z","prediction":1,"confidence":.9}
 assert client.post("/api/v1/predictions",json=event,headers=h).status_code==200
 replay=client.post("/api/v1/predictions",json=event,headers=h); assert replay.status_code==200 and replay.json()["inserted"] is False
 label={"model_id":"fraud","prediction_id":"pred-1","label":0,"observed_at":"2026-12-12T10:00:00Z"}
 assert client.post("/api/v1/labels",json=label,headers=h).status_code==200
 result=client.get("/api/v1/models/fraud/predictions/pred-1/label",headers=h); assert result.status_code==200 and result.json()["label"]==0

def test_api_rejects_missing_credentials(tmp_path):
 client=TestClient(create_app(str(tmp_path/"events.db"),api_key="secret")); assert client.post("/api/v1/predictions",json={}).status_code==401
