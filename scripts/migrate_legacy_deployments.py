"""Copy legacy shared deployment state into the API's per-workspace roots."""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from modelguard.deployment import migrate_legacy_workspace_model


def deployment_model_key(workspace_id: str, model_id: str) -> str:
    workspace_digest = hashlib.sha256(workspace_id.encode("utf-8")).hexdigest()[:16]
    model_digest = hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:24]
    return f"{workspace_digest}-{model_digest}"


def migrate(event_database: Path, legacy_root: Path, target_root: Path) -> list[dict]:
    event_database = event_database.expanduser().resolve(strict=True)
    legacy_root = legacy_root.expanduser().resolve(strict=True)
    target_root = target_root.expanduser().resolve()
    if target_root.exists():
        raise FileExistsError(target_root)
    if not (legacy_root / "deployments.sqlite3").is_file():
        raise FileNotFoundError(legacy_root / "deployments.sqlite3")

    events = sqlite3.connect(event_database.as_uri() + "?mode=ro", uri=True)
    legacy = sqlite3.connect((legacy_root / "deployments.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        integrity = legacy.execute("PRAGMA integrity_check").fetchone()
        if integrity is None or integrity[0] != "ok":
            raise RuntimeError("legacy deployment database failed integrity_check")
        if legacy.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("legacy deployment database failed foreign_key_check")
        models = events.execute(
            "SELECT workspace_id,model_id FROM models ORDER BY workspace_id,model_id"
        ).fetchall()
        model_keys = {
            deployment_model_key(workspace_id, model_id)
            for workspace_id, model_id in models
        }
        legacy_keys = {
            row[0] for row in legacy.execute(
                "SELECT model_id FROM artifacts "
                "UNION SELECT model_id FROM deployments "
                "UNION SELECT model_id FROM deployment_audit "
                "UNION SELECT model_id FROM deployment_canaries "
                "UNION SELECT model_id FROM deployment_approvals "
                "UNION SELECT model_id FROM candidate_validations"
            )
        }
        unmapped = sorted(legacy_keys - model_keys)
        if unmapped:
            raise RuntimeError(
                "legacy deployment records do not map to the current workspace/model registry: "
                + ", ".join(unmapped)
            )
    finally:
        events.close()
        legacy.close()

    grouped: dict[str, list[str]] = {}
    for workspace_id, model_id in models:
        grouped.setdefault(workspace_id, []).append(
            deployment_model_key(workspace_id, model_id)
        )

    results = []
    for workspace_id, keys in sorted(grouped.items()):
        if workspace_id == "default":
            workspace_root = target_root
        else:
            workspace_digest = hashlib.sha256(workspace_id.encode("utf-8")).hexdigest()
            workspace_root = target_root / "workspaces" / workspace_digest
        results.append(migrate_legacy_workspace_model(
            legacy_root, workspace_root, keys,
        ))
    return results


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Migrate every registered workspace's legacy shared deployment state."
    )
    parser.add_argument("--event-database", required=True, type=Path)
    parser.add_argument("--legacy-root", required=True, type=Path)
    parser.add_argument("--target-root", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(migrate(
        args.event_database, args.legacy_root, args.target_root,
    ), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
