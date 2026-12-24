import sqlite3

import pytest

from modelguard.storage.sqlite import RegistryConflictError, SQLiteEventStore


def _contract():
    return {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification",
            "metric": "accuracy",
            "label_definition": "label observed within 30 days",
            "positive_label": "1",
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


def _registered_store():
    store = SQLiteEventStore(":memory:")
    store.register_model(
        model_id="model-a", display_name="Model A",
        created_at="2026-12-01T00:00:00Z", workspace_id="default",
    )
    store.register_model_version(
        model_id="model-a", version="v1", created_at="2026-12-01T00:00:00Z",
    )
    store.register_evaluation_contract(
        workspace_id="default", model_id="model-a", contract_id="eval-v1",
        contract=_contract(), created_at="2026-12-01T00:00:00Z",
        created_by="bootstrap",
    )
    return store


def test_contract_registration_is_idempotent_and_audited():
    store = _registered_store()
    result = store.register_evaluation_contract(
        workspace_id="default", model_id="model-a", contract_id="eval-v1",
        contract=_contract(), created_at="2026-12-02T00:00:00Z",
        created_by="bootstrap",
    )
    assert result["inserted"] is False
    assert result["fingerprint"].startswith("sha256:")
    contract = store.get_evaluation_contract(
        workspace_id="default", model_id="model-a", contract_id="eval-v1",
    )
    assert contract["contract"]["schema_version"] == 1
    audit = store.list_security_audit_events(workspace_id="default")
    assert [event["action"] for event in audit] == ["evaluation_contract.registered"]
    assert store.verify_security_audit_chain(workspace_id="default")["valid"] is True


def test_contract_identity_cannot_be_reused_with_different_content():
    store = _registered_store()
    changed = _contract()
    changed["evaluation"]["protocol_version"] = "v2"
    with pytest.raises(RegistryConflictError, match="immutable"):
        store.register_evaluation_contract(
            workspace_id="default", model_id="model-a", contract_id="eval-v1",
            contract=changed, created_at="2026-12-02T00:00:00Z",
            created_by="bootstrap",
        )


def test_contract_registration_is_workspace_and_model_scoped():
    store = _registered_store()
    store.create_workspace(
        workspace_id="team-b", name="Team B", created_at="2026-12-01T00:00:00Z",
    )
    assert store.get_evaluation_contract(
        workspace_id="team-b", model_id="model-a", contract_id="eval-v1",
    ) is None
    with pytest.raises(LookupError, match="workspace"):
        store.register_evaluation_contract(
            workspace_id="team-b", model_id="model-a", contract_id="foreign",
            contract=_contract(), created_at="2026-12-02T00:00:00Z",
            created_by="bootstrap",
        )


def test_prediction_event_binds_to_registered_contract_fingerprint():
    store = _registered_store()
    inserted = store.record_prediction(
        event_id="event-1", model_id="model-a", model_version="v1",
        prediction_id="prediction-1", occurred_at="2026-12-03T00:00:00Z",
        prediction=1, workspace_id="default", evaluation_contract_id="eval-v1",
    )
    assert inserted is True
    events = store.prediction_window(
        model_id="model-a", model_version="v1",
        start="2026-12-03T00:00:00Z", end="2026-12-04T00:00:00Z",
        labels_as_of="2026-12-04T00:00:00Z",
    )
    expected = store.get_evaluation_contract(
        workspace_id="default", model_id="model-a", contract_id="eval-v1",
    )["fingerprint"]
    assert events[0]["contract_fingerprint"] == expected


def test_unknown_or_legacy_prediction_events_remain_unbound():
    store = _registered_store()
    store.record_prediction(
        event_id="legacy-event", model_id="model-a", model_version="v1",
        prediction_id="legacy-prediction", occurred_at="2026-12-03T00:00:00Z",
        prediction=1,
    )
    events = store.prediction_window(
        model_id="model-a", model_version="v1",
        start="2026-12-03T00:00:00Z", end="2026-12-04T00:00:00Z",
        labels_as_of="2026-12-04T00:00:00Z",
    )
    assert events[0]["contract_fingerprint"] is None


def test_prediction_replay_cannot_change_contract_binding():
    store = _registered_store()
    args = {
        "event_id": "event-1", "model_id": "model-a", "model_version": "v1",
        "prediction_id": "prediction-1", "occurred_at": "2026-12-03T00:00:00Z",
        "prediction": 1, "workspace_id": "default",
    }
    assert store.record_prediction(**args, evaluation_contract_id="eval-v1") is True
    assert store.record_prediction(**args, evaluation_contract_id="eval-v1") is False
    with pytest.raises(ValueError, match="different content"):
        store.record_prediction(**args)


def test_unknown_contract_is_rejected_during_ingestion():
    store = _registered_store()
    with pytest.raises(LookupError, match="evaluation contract"):
        store.record_prediction(
            event_id="event-1", model_id="model-a", model_version="v1",
            prediction_id="prediction-1", occurred_at="2026-12-03T00:00:00Z",
            prediction=1, workspace_id="default", evaluation_contract_id="missing",
        )


def test_contract_registry_is_immutable_at_sqlite_boundary():
    store = _registered_store()
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        store._connection.execute(
            "UPDATE evaluation_contracts SET fingerprint = 'forged' WHERE contract_id = 'eval-v1'"
        )
    with pytest.raises(Exception, match="immutable"):
        store._connection.execute(
            "DELETE FROM evaluation_contracts WHERE contract_id = 'eval-v1'"
        )


def test_existing_database_migrates_events_to_unknown_contract(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE workspaces (
            workspace_id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL
        );
        INSERT INTO workspaces VALUES ('default', 'Default workspace', '1970-01-01T00:00:00Z');
        CREATE TABLE models (
            model_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL DEFAULT 'default',
            display_name TEXT NOT NULL, created_at TEXT NOT NULL, metadata_json TEXT NOT NULL
        );
        INSERT INTO models VALUES ('old-model', 'default', 'Old', '2026-12-01T00:00:00Z', '{}');
        CREATE TABLE model_versions (
            model_id TEXT NOT NULL, version TEXT NOT NULL, created_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL, PRIMARY KEY(model_id, version)
        );
        INSERT INTO model_versions VALUES ('old-model', 'v1', '2026-12-01T00:00:00Z', '{}');
        CREATE TABLE prediction_events (
            event_id TEXT PRIMARY KEY, model_id TEXT NOT NULL, model_version TEXT NOT NULL,
            prediction_id TEXT NOT NULL, occurred_at TEXT NOT NULL,
            prediction_json TEXT NOT NULL, confidence REAL,
            UNIQUE(model_id, prediction_id)
        );
        INSERT INTO prediction_events VALUES (
            'old-event', 'old-model', 'v1', 'old-prediction',
            '2026-12-02T00:00:00Z', '1', NULL
        );
        CREATE TABLE label_revisions (
            revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL, label_json TEXT NOT NULL,
            observed_at TEXT NOT NULL, source TEXT NOT NULL
        );
    """)
    connection.commit()
    connection.close()
    store = SQLiteEventStore(path)
    rows = store._connection.execute(
        "SELECT contract_fingerprint FROM prediction_events WHERE event_id = 'old-event'"
    ).fetchone()
    assert rows["contract_fingerprint"] is None



def test_concurrent_contract_registration_is_single_and_audited_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = tmp_path / "concurrent-contracts.db"
    bootstrap = SQLiteEventStore(path)
    bootstrap.register_model(
        model_id="model-a", display_name="Model A",
        created_at="2026-12-01T00:00:00Z", workspace_id="default",
    )
    stores = [SQLiteEventStore(path) for _ in range(8)]
    barrier = Barrier(len(stores))

    def register(store):
        barrier.wait(timeout=10)
        return store.register_evaluation_contract(
            workspace_id="default", model_id="model-a", contract_id="eval-v1",
            contract=_contract(), created_at="2026-12-02T00:00:00Z",
            created_by="concurrent-test",
        )

    try:
        with ThreadPoolExecutor(max_workers=len(stores)) as executor:
            results = list(executor.map(register, stores))
        assert sum(result["inserted"] for result in results) == 1
        assert len({result["fingerprint"] for result in results}) == 1
        audit = bootstrap.list_security_audit_events(workspace_id="default")
        assert [event["action"] for event in audit] == ["evaluation_contract.registered"]
        assert bootstrap.verify_security_audit_chain(workspace_id="default")["valid"] is True
    finally:
        for store in stores:
            store.close()
        bootstrap.close()
