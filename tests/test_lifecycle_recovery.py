import stat
from concurrent.futures import ThreadPoolExecutor

from modelguard.lifecycle import CanaryPolicy, LifecycleLedger


def test_lifecycle_ledger_serializes_concurrent_audit_appends_and_backup(tmp_path):
    database = tmp_path / "lifecycle-live.db"
    ledger = LifecycleLedger(database)

    def write(index):
        return ledger.record_canary(
            deployment_id=f"deployment-{index}", workspace_id="workspace-a",
            model_id="model-a", checked_by="monitor",
            policy=CanaryPolicy(10, 0.1, 100, 0.1),
            requests=20, errors=0, p95_latency_ms=25, regression=0.01,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(write, range(32)))
    assert all(result.status == "passed" for result in results)
    assert ledger.verify_audit_chain()

    backup_path = ledger.backup_to(tmp_path / "backups" / "lifecycle-copy.db")
    ledger.close()
    restored = LifecycleLedger(backup_path)
    assert restored.verify_audit_chain()
    assert restored.db.execute("SELECT COUNT(*) FROM canary_checks").fetchone()[0] == 32
    assert restored.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    restored.close()



def test_file_backed_lifecycle_database_is_private(tmp_path):
    database = tmp_path / "private-lifecycle.sqlite3"
    ledger = LifecycleLedger(database)
    try:
        assert stat.S_IMODE(database.stat().st_mode) == 0o600
    finally:
        ledger.close()


def test_lifecycle_schema_adds_policy_and_decision_context_columns(tmp_path):
    import sqlite3

    database = tmp_path / "legacy-lifecycle.db"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE retraining_requests (
            request_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            investigation_id TEXT NOT NULL,
            policy_id TEXT NOT NULL,
            policy_version TEXT NOT NULL,
            status TEXT NOT NULL,
            reasons_json TEXT NOT NULL,
            requested_by TEXT NOT NULL,
            approved_by TEXT,
            created_at TEXT NOT NULL,
            approved_at TEXT,
            PRIMARY KEY(workspace_id, request_id)
        );
        CREATE TABLE candidate_validations (
            candidate_id TEXT NOT NULL,
            workspace_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reasons_json TEXT NOT NULL,
            comparisons_json TEXT NOT NULL,
            validated_by TEXT NOT NULL,
            validated_at TEXT NOT NULL,
            PRIMARY KEY(workspace_id, candidate_id)
        );
        """
    )
    connection.close()

    ledger = LifecycleLedger(database)
    retraining_columns = {
        row["name"] for row in ledger.db.execute("PRAGMA table_info(retraining_requests)")
    }
    candidate_columns = {
        row["name"] for row in ledger.db.execute("PRAGMA table_info(candidate_validations)")
    }
    assert "policy_json" in retraining_columns
    assert "decision_context_json" in candidate_columns
    ledger.close()
