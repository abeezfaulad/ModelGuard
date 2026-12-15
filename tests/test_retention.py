from modelguard.storage.sqlite import SQLiteEventStore


def test_retention_deletes_expired_prediction_and_labels_audibly_but_preserves_audit(tmp_path):
    store = SQLiteEventStore(tmp_path / "retention.db")
    store.register_model(model_id="m1", display_name="M1",
                         created_at="2026-12-01T00:00:00Z")
    store.register_model_version(model_id="m1", version="v1",
                                 created_at="2026-12-01T00:00:00Z")
    store.record_prediction(event_id="old", model_id="m1", model_version="v1",
                            prediction_id="p-old", occurred_at="2026-12-01T00:00:00Z",
                            prediction={"class": 1})
    store.attach_label(model_id="m1", prediction_id="p-old", label=1,
                       observed_at="2026-12-02T00:00:00Z")
    store.record_prediction(event_id="new", model_id="m1", model_version="v1",
                            prediction_id="p-new", occurred_at="2026-12-14T00:00:00Z",
                            prediction={"class": 0})
    store.record_security_audit_event(
        workspace_id="default", occurred_at="2026-12-14T00:00:00Z",
        actor_credential_id="bootstrap", action="test.marker",
        target_id="marker", details={"keep": True},
    )
    store.create_retention_policy(
        workspace_id="default", data_class="prediction_events",
        policy_version="v1", retention_days=7, enabled=True,
        created_at="2026-12-14T00:00:00Z", created_by="bootstrap",
    )
    result = store.apply_retention_policy(
        workspace_id="default", data_class="prediction_events",
        policy_version="v1", now="2026-12-14T12:00:00Z",
        actor_credential_id="bootstrap",
    )
    assert result["deleted_count"] == 1
    assert store.latest_label(model_id="m1", prediction_id="p-old") is None
    assert store.latest_label(model_id="m1", prediction_id="p-new") is None
    assert store.verify_security_audit_chain(workspace_id="default")["valid"] is True
    assert store.list_security_audit_events(workspace_id="default", limit=10)


def test_legal_hold_prevents_expiry_until_explicit_release(tmp_path):
    store = SQLiteEventStore(tmp_path / "hold.db")
    store.register_model(model_id="m1", display_name="M1",
                         created_at="2026-12-01T00:00:00Z")
    store.register_model_version(model_id="m1", version="v1",
                                 created_at="2026-12-01T00:00:00Z")
    store.record_prediction(event_id="held", model_id="m1", model_version="v1",
                            prediction_id="p-held", occurred_at="2026-12-01T00:00:00Z",
                            prediction=1)
    store.create_retention_policy(
        workspace_id="default", data_class="prediction_events",
        policy_version="v1", retention_days=1, enabled=True,
        created_at="2026-12-14T00:00:00Z", created_by="bootstrap",
    )
    assert store.add_retention_hold(
        workspace_id="default", event_id="held", reason_code="incident_42",
        created_at="2026-12-14T00:00:00Z", created_by="bootstrap",
    )
    held = store.apply_retention_policy(
        workspace_id="default", data_class="prediction_events",
        policy_version="v1", now="2026-12-14T12:00:00Z",
        actor_credential_id="bootstrap",
    )
    assert held["deleted_count"] == 0
    assert store.latest_label(model_id="m1", prediction_id="p-held") is None
    assert store.release_retention_hold(
        workspace_id="default", event_id="held",
        occurred_at="2026-12-14T13:00:00Z", released_by="bootstrap",
    )
    released = store.apply_retention_policy(
        workspace_id="default", data_class="prediction_events",
        policy_version="v1", now="2026-12-14T14:00:00Z",
        actor_credential_id="bootstrap",
    )
    assert released["deleted_count"] == 1


def test_retention_policy_is_immutable_and_workspace_scoped(tmp_path):
    import pytest
    from modelguard.storage.sqlite import RegistryConflictError

    store = SQLiteEventStore(tmp_path / "policy.db")
    store.create_workspace(workspace_id="other", name="Other",
                           created_at="2026-12-14T00:00:00Z")
    store.create_retention_policy(
        workspace_id="default", data_class="prediction_events",
        policy_version="v1", retention_days=30, enabled=True,
        created_at="2026-12-14T00:00:00Z", created_by="bootstrap",
    )
    with pytest.raises(RegistryConflictError):
        store.create_retention_policy(
            workspace_id="default", data_class="prediction_events",
            policy_version="v1", retention_days=60, enabled=True,
            created_at="2026-12-14T00:00:00Z", created_by="bootstrap",
        )
    with pytest.raises(LookupError):
        store.apply_retention_policy(
            workspace_id="other", data_class="prediction_events",
            policy_version="v1", now="2026-12-14T12:00:00Z",
            actor_credential_id="other-admin",
        )
