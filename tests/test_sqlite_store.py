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
