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
