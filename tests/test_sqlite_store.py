import stat
import sqlite3

import pytest

from modelguard.storage.sqlite import EventConflictError, SQLiteEventStore


def make_store():
    return SQLiteEventStore(":memory:")


def record(store):
    store.register_model(
        model_id="fraud", display_name="Fraud detector",
        created_at="2026-12-11T00:00:00Z",
    )
    store.register_model_version(
        model_id="fraud", version="1.0",
        created_at="2026-12-11T00:00:00Z",
    )
    return store.record_prediction(
        event_id="evt-1", model_id="fraud", model_version="1.0",
        prediction_id="pred-1", occurred_at="2026-12-11T10:00:00Z",
        prediction=1, confidence=0.91,
    )


def test_prediction_insert_and_exact_replay_are_idempotent():
    store = make_store()
    assert record(store) is True
    assert record(store) is False


def test_event_id_cannot_be_reused_for_different_payload():
    store = make_store()
    record(store)
    with pytest.raises(EventConflictError):
        store.record_prediction(
            event_id="evt-1", model_id="fraud", model_version="1.0",
            prediction_id="pred-1", occurred_at="2026-12-11T10:00:00Z",
            prediction=0, confidence=0.91,
        )


def test_delayed_label_and_correction_history():
    store = make_store()
    record(store)
    assert store.latest_label(model_id="fraud", prediction_id="pred-1") is None
    assert store.attach_label(
        model_id="fraud", prediction_id="pred-1", label=0,
        observed_at="2026-12-12T10:00:00Z",
    ) is True
    assert store.attach_label(
        model_id="fraud", prediction_id="pred-1", label=0,
        observed_at="2026-12-12T10:00:00Z",
    ) is False
    assert store.attach_label(
        model_id="fraud", prediction_id="pred-1", label=1,
        observed_at="2026-12-13T10:00:00Z", source="corrected-ground-truth",
    ) is True
    latest = store.latest_label(model_id="fraud", prediction_id="pred-1")
    assert latest["label"] == 1
    assert latest["revision"] == 2


def test_label_for_unknown_prediction_is_rejected():
    store = make_store()
    with pytest.raises(LookupError):
        store.attach_label(
            model_id="fraud", prediction_id="missing", label=1,
            observed_at="2026-12-12T10:00:00Z",
        )


def test_shared_store_serializes_concurrent_duplicate_events():
    from concurrent.futures import ThreadPoolExecutor

    store = make_store()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: record(store), range(16)))
    assert results.count(True) == 1
    assert results.count(False) == 15

def test_existing_event_database_is_migrated_without_losing_identity(tmp_path):
    import sqlite3

    database = tmp_path / "legacy.db"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE prediction_events (
            event_id TEXT PRIMARY KEY, model_id TEXT NOT NULL,
            model_version TEXT NOT NULL, prediction_id TEXT NOT NULL,
            occurred_at TEXT NOT NULL, prediction_json TEXT NOT NULL,
            confidence REAL, UNIQUE(model_id, prediction_id)
        );
        CREATE TABLE label_revisions (
            revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL REFERENCES prediction_events(event_id),
            label_json TEXT NOT NULL, observed_at TEXT NOT NULL, source TEXT NOT NULL
        );
        INSERT INTO prediction_events VALUES (
            'legacy-event', 'legacy-model', 'v1', 'legacy-prediction',
            '2026-12-10T10:00:00Z', '1', 0.8
        );
        """
    )
    connection.commit()
    connection.close()

    store = SQLiteEventStore(database)
    models = store.list_models()
    assert models[0]["model_id"] == "legacy-model"
    assert models[0]["versions"][0]["version"] == "v1"
    assert store.latest_label(
        model_id="legacy-model", prediction_id="legacy-prediction"
    ) is None


def test_prediction_window_excludes_future_labels_and_uses_latest_known_revision():
    store = make_store()
    record(store)
    # Simulate out-of-order label delivery: the later observation arrives first.
    store.attach_label(
        model_id="fraud", prediction_id="pred-1", label=1,
        observed_at="2026-12-14T12:00:00Z", source="later-correction",
    )
    store.attach_label(
        model_id="fraud", prediction_id="pred-1", label=0,
        observed_at="2026-12-12T12:00:00Z",
    )
    events = store.prediction_window(
        model_id="fraud", model_version="1.0",
        start="2026-12-11T00:00:00+00:00",
        end="2026-12-12T00:00:00+00:00",
        labels_as_of="2026-12-13T00:00:00+00:00",
    )
    assert len(events) == 1
    assert events[0]["label"] == 0
    assert events[0]["label_revision"] == 2


def test_prediction_window_validates_timezone_and_order():
    store = make_store()
    with pytest.raises(ValueError, match="timezone"):
        store.prediction_window(
            model_id="fraud", model_version="1.0",
            start="2026-12-11T00:00:00", end="2026-12-12T00:00:00Z",
            labels_as_of="2026-12-13T00:00:00Z",
        )
    with pytest.raises(ValueError, match="earlier"):
        store.prediction_window(
            model_id="fraud", model_version="1.0",
            start="2026-12-12T00:00:00Z", end="2026-12-11T00:00:00Z",
            labels_as_of="2026-12-13T00:00:00Z",
        )


def test_api_credentials_expire_and_revoke_at_storage_boundary():
    from modelguard.security import hash_api_key

    store = make_store()
    store.create_api_credential(
        credential_id="expired-key",
        key_hash=hash_api_key("expired-secret"),
        workspace_id="default",
        role="reader",
        created_at="2026-12-01T00:00:00Z",
        expires_at="2026-12-02T00:00:00Z",
    )
    assert store.authenticate_api_key(
        key_hash=hash_api_key("expired-secret"), now="2026-12-03T00:00:00Z",
    ) is None

    store.create_api_credential(
        credential_id="revoked-key",
        key_hash=hash_api_key("revoked-secret"),
        workspace_id="default",
        role="reader",
        created_at="2026-12-01T00:00:00Z",
    )
    assert store.revoke_api_credential(
        credential_id="revoked-key", workspace_id="default",
        revoked_at="2026-12-02T00:00:00Z",
    ) is True
    assert store.authenticate_api_key(
        key_hash=hash_api_key("revoked-secret"), now="2026-12-03T00:00:00Z",
    ) is None


def test_model_ownership_is_workspace_scoped():
    store = make_store()
    record(store)
    store.create_workspace(
        workspace_id="other", name="Other", created_at="2026-12-11T00:00:00Z",
    )
    assert store.model_in_workspace(model_id="fraud", workspace_id="default") is True
    assert store.model_in_workspace(model_id="fraud", workspace_id="other") is False
    assert store.list_models(workspace_id="other") == []


def test_credential_creation_rolls_back_if_security_audit_cannot_be_written():
    from modelguard.security import hash_api_key

    store = make_store()
    with pytest.raises(ValueError, match="identity fields"):
        store.create_api_credential_with_audit(
            credential_id="orphan-key",
            key_hash=hash_api_key("orphan-secret"),
            workspace_id="default",
            role="reader",
            created_at="2026-12-11T00:00:00Z",
            actor_credential_id="",
        )
    assert store.get_api_credential(
        credential_id="orphan-key", workspace_id="default",
    ) is None
    assert store.list_security_audit_events(workspace_id="default") == []


def test_workspace_membership_is_idempotent_audited_and_revocable():
    store = make_store()
    kwargs = {
        "issuer": "https://identity.example.test/",
        "subject": "user-1",
        "workspace_id": "default",
        "role": "reader",
        "occurred_at": "2026-12-11T00:00:00Z",
        "actor_credential_id": "bootstrap",
    }
    assert store.set_workspace_membership(**kwargs) is True
    assert store.set_workspace_membership(**kwargs) is False
    membership = store.get_workspace_membership(
        issuer=kwargs["issuer"], subject=kwargs["subject"], workspace_id="default",
    )
    assert membership["role"] == "reader"
    assert len(store.list_security_audit_events(workspace_id="default")) == 1
    assert store.revoke_workspace_membership(
        issuer=kwargs["issuer"], subject=kwargs["subject"],
        workspace_id="default", occurred_at="2026-12-12T00:00:00Z",
        actor_credential_id="bootstrap",
    ) is True
    assert store.get_workspace_membership(
        issuer=kwargs["issuer"], subject=kwargs["subject"], workspace_id="default",
    ) is None
    assert store.verify_security_audit_chain(workspace_id="default")["valid"] is True


def test_workspace_membership_prevents_removing_last_owner():
    store = make_store()
    issuer = "https://identity.example.test/"
    store.set_workspace_membership(
        issuer=issuer, subject="owner-1", workspace_id="default", role="owner",
        occurred_at="2026-12-11T00:00:00Z", actor_credential_id="bootstrap",
    )
    with pytest.raises(ValueError, match="last active workspace owner"):
        store.revoke_workspace_membership(
            issuer=issuer, subject="owner-1", workspace_id="default",
            occurred_at="2026-12-12T00:00:00Z", actor_credential_id="bootstrap",
        )
    with pytest.raises(ValueError, match="last active workspace owner"):
        store.set_workspace_membership(
            issuer=issuer, subject="owner-1", workspace_id="default", role="reader",
            occurred_at="2026-12-12T00:00:00Z", actor_credential_id="bootstrap",
        )


def test_membership_roles_are_validated_and_workspace_scoped():
    store = make_store()
    store.create_workspace(
        workspace_id="second", name="Second", created_at="2026-12-11T00:00:00Z",
    )
    with pytest.raises(ValueError, match="unsupported membership role"):
        store.set_workspace_membership(
            issuer="https://identity.example.test/", subject="user-1",
            workspace_id="default", role="superuser",
            occurred_at="2026-12-11T00:00:00Z", actor_credential_id="bootstrap",
        )
    assert store.get_workspace_membership(
        issuer="https://identity.example.test/", subject="user-1",
        workspace_id="second",
    ) is None


def test_backup_restore_preserves_registry_events_labels_and_audit_chain(tmp_path):
    source = tmp_path / "live.db"
    destination = tmp_path / "backups" / "snapshot.db"
    store = SQLiteEventStore(source)
    record(store)
    store.attach_label(
        model_id="fraud", prediction_id="pred-1", label=0,
        observed_at="2026-12-12T10:00:00Z",
    )
    store.record_audit_event(
        occurred_at="2026-12-12T11:00:00Z", actor="test-operator",
        action="test.snapshot", model_id="fraud", model_version="1.0",
        entity_type="model", entity_id="fraud", details={"purpose": "backup-test"},
    )

    backup_path = store.backup_to(destination)
    assert backup_path == destination.resolve()
    restored = SQLiteEventStore(backup_path)
    try:
        assert restored.list_models()[0]["model_id"] == "fraud"
        assert restored.latest_label(
            model_id="fraud", prediction_id="pred-1"
        )["label"] == 0
        assert restored.verify_audit_chain()["valid"] is True
        assert restored._connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        restored.close()
        store.close()


def test_backup_refuses_to_overwrite_live_database(tmp_path):
    database = tmp_path / "live.db"
    store = SQLiteEventStore(database)
    try:
        with pytest.raises(ValueError, match="differ from the live database"):
            store.backup_to(database)
    finally:
        store.close()

def test_legacy_evaluation_runs_migrate_model_artifact_digest_column(tmp_path):
    database = tmp_path / "legacy-evaluation-runs.db"
    connection = sqlite3.connect(database)
    connection.execute("""
        CREATE TABLE evaluation_runs (
            workspace_id TEXT NOT NULL, run_id TEXT NOT NULL,
            model_id TEXT NOT NULL, model_version TEXT NOT NULL,
            contract_fingerprint TEXT NOT NULL, performance_kind TEXT NOT NULL,
            metric_name TEXT NOT NULL, window_start TEXT NOT NULL,
            window_end TEXT NOT NULL, labels_as_of TEXT NOT NULL,
            sample_count INTEGER NOT NULL, metrics_json TEXT NOT NULL,
            snapshot_fingerprint TEXT NOT NULL, cohort_fingerprint TEXT,
            attestation_key_id TEXT, attestation_fingerprint TEXT,
            evaluator_version TEXT, evaluator_image_digest TEXT,
            created_at TEXT NOT NULL, created_by TEXT NOT NULL,
            PRIMARY KEY(workspace_id, run_id)
        )
    """)
    connection.commit()
    connection.close()

    store = SQLiteEventStore(database)
    try:
        columns = {
            row["name"] for row in store._connection.execute("PRAGMA table_info(evaluation_runs)")
        }
        assert "model_artifact_sha256" in columns
    finally:
        store.close()



def test_file_backed_event_store_database_is_private(tmp_path):
    database = tmp_path / "private-event-store.sqlite3"
    store = SQLiteEventStore(database)
    try:
        assert stat.S_IMODE(database.stat().st_mode) == 0o600
    finally:
        store.close()


def test_label_idempotency_key_prevents_duplicate_out_of_order_replay():
    store = make_store()
    record(store)
    first = {
        "model_id": "fraud", "prediction_id": "pred-1", "label": 0,
        "observed_at": "2026-12-12T10:00:00Z",
        "source": "ground-truth", "idempotency_key": "label-event-1",
    }
    correction = {
        **first, "label": 1, "observed_at": "2026-12-13T10:00:00Z",
        "source": "corrected-ground-truth", "idempotency_key": "label-event-2",
    }
    assert store.attach_label(**first) is True
    assert store.attach_label(**correction) is True
    assert store.attach_label(**first) is False
    latest = store.latest_label(model_id="fraud", prediction_id="pred-1")
    assert latest["label"] == 1
    assert latest["revision"] == 2


def test_label_idempotency_key_cannot_be_reused_for_different_content():
    store = make_store()
    record(store)
    store.attach_label(
        model_id="fraud", prediction_id="pred-1", label=0,
        observed_at="2026-12-12T10:00:00Z", idempotency_key="same-key",
    )
    with pytest.raises(EventConflictError, match="idempotency_key"):
        store.attach_label(
            model_id="fraud", prediction_id="pred-1", label=1,
            observed_at="2026-12-13T10:00:00Z", idempotency_key="same-key",
        )


def test_legacy_label_table_is_migrated_with_nullable_idempotency_key(tmp_path):
    import sqlite3

    database = tmp_path / "legacy-labels.db"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE prediction_events (
            event_id TEXT PRIMARY KEY, model_id TEXT NOT NULL,
            model_version TEXT NOT NULL, prediction_id TEXT NOT NULL,
            occurred_at TEXT NOT NULL, prediction_json TEXT NOT NULL,
            confidence REAL, UNIQUE(model_id, prediction_id)
        );
        CREATE TABLE label_revisions (
            revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL REFERENCES prediction_events(event_id),
            label_json TEXT NOT NULL, observed_at TEXT NOT NULL, source TEXT NOT NULL
        );
        INSERT INTO prediction_events VALUES (
            'legacy-event', 'legacy-model', 'v1', 'legacy-prediction',
            '2026-12-10T10:00:00Z', '1', 0.8
        );
        INSERT INTO label_revisions(event_id, label_json, observed_at, source)
        VALUES ('legacy-event', '0', '2026-12-11T10:00:00Z', 'ground-truth');
        """
    )
    connection.commit()
    connection.close()

    store = SQLiteEventStore(database)
    columns = {
        row["name"] for row in store._connection.execute("PRAGMA table_info(label_revisions)")
    }
    assert "idempotency_key" in columns
    event_columns = {
        row["name"] for row in store._connection.execute("PRAGMA table_info(prediction_events)")
    }
    assert {"features_json", "schema_version"}.issubset(event_columns)
    assert store.latest_label(
        model_id="legacy-model", prediction_id="legacy-prediction",
    )["label"] == 0
    store.close()


def test_label_idempotency_key_serializes_concurrent_replays_once():
    from concurrent.futures import ThreadPoolExecutor

    store = make_store()
    record(store)
    arguments = {
        "model_id": "fraud", "prediction_id": "pred-1", "label": 0,
        "observed_at": "2026-12-12T10:00:00Z",
        "source": "ground-truth", "idempotency_key": "concurrent-label-1",
    }
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.attach_label(**arguments), range(24)))
    assert results.count(True) == 1
    assert results.count(False) == 23


def test_feature_schema_registration_is_immutable_and_version_bound():
    store = make_store()
    record(store)
    schema = {"type": "object", "required": ["amount"],
              "properties": {"amount": {"type": "number", "minimum": 0}}}
    assert store.register_feature_schema(
        model_id="fraud", model_version="1.0", schema_version="1",
        schema=schema, created_at="2026-12-15T00:00:00Z",
    ) is True
    assert store.register_feature_schema(
        model_id="fraud", model_version="1.0", schema_version="1",
        schema=schema, created_at="2026-12-15T00:00:00Z",
    ) is False
    assert store.get_feature_schema(
        model_id="fraud", model_version="1.0", schema_version="1"
    )["schema"] == schema
