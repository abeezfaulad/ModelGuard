def evaluation_contract():
    return {
        "schema_version": 1,
        "task": {
            "kind": "binary_classification", "metric": "accuracy",
            "label_definition": "fraud confirmed within 30 days", "positive_label": "1",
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


import pytest

from modelguard.storage.sqlite import EventConflictError, RegistryConflictError, SQLiteEventStore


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


def test_evaluation_contract_registration_is_immutable_and_audited():
    store = make_store()
    result = store.register_evaluation_contract(
        workspace_id="default", contract_id="fraud-eval", version="1",
        contract=evaluation_contract(), created_at="2026-12-20T00:00:00Z",
        actor_credential_id="bootstrap",
    )
    assert result["inserted"] is True
    replay = store.register_evaluation_contract(
        workspace_id="default", contract_id="fraud-eval", version="1",
        contract=evaluation_contract(), created_at="2026-12-20T00:01:00Z",
        actor_credential_id="bootstrap",
    )
    assert replay["inserted"] is False
    assert replay["fingerprint"] == result["fingerprint"]
    changed = evaluation_contract()
    changed["population"]["definition_fingerprint"] = "sha256:" + "6" * 64
    with pytest.raises(RegistryConflictError, match="different canonical content"):
        store.register_evaluation_contract(
            workspace_id="default", contract_id="fraud-eval", version="1",
            contract=changed, created_at="2026-12-20T00:02:00Z",
            actor_credential_id="bootstrap",
        )
    audit = store.list_security_audit_events(workspace_id="default")
    assert any(item["action"] == "evaluation_contract.registered" for item in audit)


def test_prediction_binds_registered_contract_and_preserves_unknown_legacy_state():
    store = make_store()
    record(store)
    store.register_evaluation_contract(
        workspace_id="default", contract_id="fraud-eval", version="1",
        contract=evaluation_contract(), created_at="2026-12-20T00:00:00Z",
        actor_credential_id="bootstrap",
    )
    assert store.record_prediction(
        event_id="evt-contract", model_id="fraud", model_version="1.0",
        prediction_id="pred-contract", occurred_at="2026-12-11T11:00:00Z",
        prediction=1, evaluation_contract_id="fraud-eval",
        evaluation_contract_version="1",
    ) is True
    events = store.prediction_window(
        model_id="fraud", model_version="1.0",
        start="2026-12-11T00:00:00Z", end="2026-12-12T00:00:00Z",
        labels_as_of="2026-12-12T00:00:00Z",
    )
    legacy = next(item for item in events if item["prediction_id"] == "pred-1")
    bound = next(item for item in events if item["prediction_id"] == "pred-contract")
    assert legacy["evaluation_contract_id"] is None
    assert legacy["evaluation_contract_fingerprint"] is None
    assert bound["evaluation_contract_id"] == "fraud-eval"
    assert bound["evaluation_contract_fingerprint"].startswith("sha256:")


def test_prediction_cannot_bind_contract_from_another_workspace():
    store = make_store()
    store.create_workspace(
        workspace_id="other", name="Other", created_at="2026-12-20T00:00:00Z",
    )
    store.register_model(
        model_id="other-model", display_name="Other model",
        created_at="2026-12-20T00:00:00Z", workspace_id="other",
    )
    store.register_model_version(
        model_id="other-model", version="1", created_at="2026-12-20T00:00:00Z",
    )
    store.register_evaluation_contract(
        workspace_id="default", contract_id="fraud-eval", version="1",
        contract=evaluation_contract(), created_at="2026-12-20T00:00:00Z",
        actor_credential_id="bootstrap",
    )
    with pytest.raises(LookupError, match="model workspace"):
        store.record_prediction(
            event_id="other-event", model_id="other-model", model_version="1",
            prediction_id="other-prediction", occurred_at="2026-12-20T01:00:00Z",
            prediction=1, evaluation_contract_id="fraud-eval",
            evaluation_contract_version="1",
        )


def test_prediction_replay_cannot_change_evaluation_contract():
    store = make_store()
    store.register_model(
        model_id="fraud", display_name="Fraud detector",
        created_at="2026-12-20T00:00:00Z",
    )
    store.register_model_version(
        model_id="fraud", version="1.0", created_at="2026-12-20T00:00:00Z",
    )
    store.register_evaluation_contract(
        workspace_id="default", contract_id="fraud-eval", version="1",
        contract=evaluation_contract(), created_at="2026-12-20T00:00:00Z",
        actor_credential_id="bootstrap",
    )
    kwargs = dict(
        event_id="bound-event", model_id="fraud", model_version="1.0",
        prediction_id="bound-prediction", occurred_at="2026-12-20T01:00:00Z",
        prediction=1, evaluation_contract_id="fraud-eval",
        evaluation_contract_version="1",
    )
    assert store.record_prediction(**kwargs) is True
    assert store.record_prediction(**kwargs) is False
    with pytest.raises(EventConflictError):
        store.record_prediction(**{
            **kwargs, "evaluation_contract_id": None,
            "evaluation_contract_version": None,
        })
