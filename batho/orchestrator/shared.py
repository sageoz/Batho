"""Shared orchestration lifecycle helpers and public artifact graph loader."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.shared")


def decode_precompiled_batch(batch: list[dict]) -> list[dict]:
    """Decode msgpack+zstd blobs into agent/storage/rels dicts for BathoBundleWriter."""
    import msgpack
    import zstandard as zstd

    from batho.modules.storage.arrow_bundle.helpers import expand_graph_payload

    dctx = zstd.ZstdDecompressor()
    result = []
    for b in batch:
        try:
            agent_view = expand_graph_payload(
                msgpack.unpackb(dctx.decompress(b["agent_blob"]))
            )
        except Exception as exc:
            LOGGER.error(
                "decode_precompiled_agent_blob_failed",
                file_path=b["file_path"],
                error=str(exc),
            )
            raise
        try:
            storage_view = expand_graph_payload(
                msgpack.unpackb(dctx.decompress(b["storage_blob"]))
            )
            for ent in storage_view.get("entities", []):
                ent.setdefault("leading_whitespace", "")
                ent.setdefault("trailing_whitespace", "")
        except Exception as exc:
            LOGGER.error(
                "decode_precompiled_storage_blob_failed",
                file_path=b["file_path"],
                error=str(exc),
            )
            raise
        try:
            rels_raw = msgpack.unpackb(dctx.decompress(b["rels_blob"]))
            rels = rels_raw if isinstance(rels_raw, list) else []
        except Exception as exc:
            LOGGER.error(
                "decode_precompiled_rels_blob_failed",
                file_path=b["file_path"],
                error=str(exc),
            )
            raise
        result.append(
            {
                "file_path": b["file_path"],
                "content_hash": b["content_hash"],
                "agent_view_data": agent_view,
                "storage_delta_data": storage_view,
                "relationships_data": rels,
            }
        )
    return result


def plugin_report_payload(plugin_host: Any, telemetry: dict) -> dict:
    """Assemble the §6.5 report payload: registered packs + hook telemetry."""
    packs: list[dict[str, str]] = []
    for reg in plugin_host.data_registrations():
        packs.append(
            {"id": reg.plugin_id, "class": reg.plugin_class, "version": reg.version}
        )
    for reg in plugin_host.hook_registrations():
        packs.append(
            {
                "id": reg.plugin.plugin_id,
                "class": reg.plugin_class,
                "version": reg.plugin.version,
            }
        )
    for reg in plugin_host.rule_registrations():
        packs.append(
            {"id": reg.plugin_id, "class": reg.plugin_class, "version": reg.version}
        )
    return {
        "fingerprint": telemetry.get("plugin_fingerprint"),
        "packs": packs,
        "hook_telemetry": telemetry.get("hook_telemetry"),
    }


def ensure_agent_layout_best_effort(root: Path) -> None:
    """Ensure `.batho/agent/{decisions,plugins}/` exists after lifecycle writes."""
    try:
        from batho.modules.agent_layer import ensure_agent_layout

        ensure_agent_layout(root)
    except Exception as exc:
        LOGGER.warning("agent_layout_init_failed", error=str(exc))


def clear_communities_ipc(
    bundle_dir: Path,
    db: Any,
    run_uuid: str = "",
) -> None:
    """Commit an empty communities generation when detection is disabled."""
    active_path = db.active_table_path("communities")
    if active_path is None:
        return
    try:
        from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA

        db.commit_simple_table("communities", [], COMMUNITIES_SCHEMA, run_uuid)
        LOGGER.info("communities_cleared_detection_disabled", path=str(active_path))
    except Exception as exc:
        LOGGER.warning("communities_clear_failed", error=str(exc))


def stale_community_review_payload(db: Any, root: Path) -> dict | None:
    """Rewrite the review bundle from an empty row set when detection failed."""
    try:
        from batho.modules.enrich.community_review import (
            build_community_review_bundle,
        )

        return build_community_review_bundle(root, db=db, rows=[])
    except Exception as exc:
        LOGGER.warning("community_review_stale_override_failed", error=str(exc))
        return None


def apply_no_plugins_env(no_plugins: bool) -> None:
    """Disable rule enrichment via the inherited environment for --no-plugins."""
    if not no_plugins:
        return
    if "BATHO_RULES_ENABLED" not in os.environ:
        os.environ["BATHO_RULES_ENABLED"] = "false"
    LOGGER.warning(
        "build_no_plugins_rules_disabled",
        detail="rule engine unloaded (rules.enabled=false via "
        "BATHO_RULES_ENABLED); bsg.* rule enrichment absent",
    )


def compute_run_metrics(store: Any, db: Any, root: Path) -> dict:
    """Compute run metrics from the Arrow scratch store."""
    from batho.modules.storage.arrow_store.metrics import (
        compute_run_metrics as _compute,
    )

    return _compute(store, db, root)


def load_graph_from_artifact(
    db: Any,
    run_internal_id: int,
    root: Path,
    include_storage: bool = True,
) -> tuple[Any, dict[str, dict[str, Any]], dict[str, Any], dict[str, str]]:
    """Rebuild the in-memory graph + per-file bookkeeping from run artifacts.

    Returns (graph, file_views, tracking, eid_to_relfile) where file_views maps
    repo-relative path -> {"entities": [Entity], "rels": [dict]} and
    eid_to_relfile maps entity_id -> repo-relative file path.
    """
    from batho.core.schemas import Entity, Relationship
    from batho.modules.graph.builder.codegraph import InMemoryGraph

    artifacts = db.get_file_artifacts(run_internal_id, include_storage=include_storage)
    tracking = db.get_all_file_tracking()

    entities_by_id: dict[str, Entity] = {}
    file_views: dict[str, dict[str, Any]] = {}
    eid_to_relfile: dict[str, str] = {}
    all_rels: list[Relationship] = []

    for artifact in artifacts:
        file_path = artifact["file_path"]
        abs_fp = str((root / file_path).resolve())
        g = artifact.get("graph") or {}
        ents: list[Entity] = []
        for e in g.get("entities") or []:
            e["file"] = abs_fp
            if e.get("leading_whitespace") is None:
                e["leading_whitespace"] = ""
            if e.get("trailing_whitespace") is None:
                e["trailing_whitespace"] = ""
            try:
                ent = Entity.from_dict(e)
            except Exception as exc:
                LOGGER.debug(
                    "graph_loader_entity_restore_skipped",
                    file=abs_fp,
                    error=str(exc),
                )
                continue
            entities_by_id[ent.id] = ent
            eid_to_relfile[ent.id] = file_path
            ents.append(ent)

        file_rels: list[dict] = []
        for r in g.get("relationships") or []:
            file_rels.append(r)
            try:
                all_rels.append(Relationship.from_dict(r))
            except Exception as exc:
                LOGGER.debug(
                    "graph_loader_relationship_restore_skipped",
                    file=abs_fp,
                    error=str(exc),
                )
                continue

        file_views[file_path] = {"entities": ents, "rels": file_rels}

    graph = InMemoryGraph(entities=entities_by_id, relationships=all_rels)
    return graph, file_views, tracking, eid_to_relfile
