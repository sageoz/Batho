"""tests/support/cli_enrich_helpers.py — shared enrich CLI telemetry helpers."""

from __future__ import annotations

from pathlib import Path


def emit_telemetry(_self, root: Path, run_uuid: str, rule_stats: dict) -> None:
    """Create and finalize a plugin-apply run carrying rule telemetry."""
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle

    db = BathoBundle(root)
    internal = db.create_run(run_uuid, root_path=str(root))
    db.complete_run(run_uuid, is_patch=True)
    db.finalize_run_artifacts(internal, artifacts={"rule_stats": rule_stats})
