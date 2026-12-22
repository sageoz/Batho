"""Orchestrator for `batho gc` — garbage collection and bundle maintenance.

Deletes specific runs/artifacts, prunes runs older than N days, vacuums
orphaned Arrow IPC generations, and provides status reports.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from batho.modules.storage.arrow_bundle import get_bundle, resolve_bundle_dir
from batho.orchestrator.lifecycle import LockContendedError, repo_mutation_lock
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.gc")


@dataclass
class GCOptions:
    root: Path
    command: str
    run_uuid: str | None = None
    older_than: int | None = None
    verbose: bool = False


def run_gc(options: GCOptions) -> dict[str, Any]:
    root = options.root.resolve()
    if not root.exists():
        return {"success": False, "message": f"Repository root does not exist: {root}"}
    if not root.is_dir():
        return {
            "success": False,
            "message": f"Repository root is not a directory: {root}",
        }

    bundle_dir = resolve_bundle_dir(root)
    if not (bundle_dir / "meta.json").exists():
        return {"success": False, "message": f"No artifact bundle found at {root}."}

    db = get_bundle(root)

    if options.command in {"run", "runs", "vacuum", "orphans"}:
        try:
            with repo_mutation_lock(root):
                return _run_gc_command(options, db, bundle_dir)
        except LockContendedError as exc:
            LOGGER.warning("gc_lock_contended", error=str(exc))
            return {"success": False, "message": str(exc)}
    return _run_gc_command(options, db, bundle_dir)


def _parse_started_at(value: Any) -> datetime | None:
    """Parse a run's started_at into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            LOGGER.debug("gc_started_at_unparseable", started_at=value)
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _run_gc_command(options: GCOptions, db: Any, bundle_dir: Path) -> dict[str, Any]:
    if options.command == "run":
        if not options.run_uuid:
            return {"success": False, "message": "Missing run_uuid"}

        run = db.get_run(options.run_uuid)
        if not run:
            return {"success": False, "message": f"Run not found: {options.run_uuid}"}

        db.delete_run(options.run_uuid)
        return {
            "success": True,
            "message": f"Successfully deleted run {options.run_uuid}.",
        }

    elif options.command == "runs":
        if options.older_than is None or options.older_than < 0:
            return {"success": False, "message": "Invalid older-than threshold"}

        threshold_dt = datetime.now(timezone.utc) - timedelta(days=options.older_than)

        all_runs = db.list_runs()
        old_uuids: list[str] = []
        for row in all_runs:
            started = _parse_started_at(row.get("started_at"))
            if started is not None and started < threshold_dt:
                old_uuids.append(row["run_uuid"])
        old_uuids = sorted(old_uuids)

        if not old_uuids:
            return {
                "success": True,
                "message": f"No runs found older than {options.older_than} days.",
            }

        for run_uuid in old_uuids:
            db.delete_run(run_uuid)

        return {
            "success": True,
            "message": f"Successfully deleted {len(old_uuids)} runs older than {options.older_than} days: {', '.join(old_uuids)}.",
        }

    elif options.command in {"vacuum", "orphans"}:
        deleted = db.garbage_collect()
        if options.command == "orphans":
            return {
                "success": True,
                "message": f"Orphan sweep complete — {deleted} stale IPC file(s) removed.",
            }
        return {
            "success": True,
            "message": f"GC complete — {deleted} orphaned IPC generation(s) removed.",
        }

    elif options.command == "status":
        stats = db.get_stats()
        tables = stats.get("tables", {})
        total_mb = sum(t.get("size_bytes", 0) for t in tables.values()) / (1024 * 1024)
        runs_count = tables.get("runs", {}).get("rows", 0)
        tracking_count = tables.get("file_tracking", {}).get("rows", 0)
        artifacts_count = tables.get("run_artifacts", {}).get("rows", 0)
        msg = (
            f"Storage Status for {bundle_dir.name}:\n"
            f"  Total artifact size: {total_mb:.2f} MB\n"
            f"  Arrow generation:    {stats.get('generation', 0)}\n"
            f"  Total runs:          {runs_count}\n"
            f"  File tracking:       {tracking_count}\n"
            f"  Run artifacts:       {artifacts_count}\n"
            f"  Last run:            {stats.get('last_run_uuid', 'none')}"
        )
        return {"success": True, "message": msg}

    else:
        return {"success": False, "message": f"Unknown gc command: {options.command}"}
