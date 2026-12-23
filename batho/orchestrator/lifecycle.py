"""batho/orchestrator/lifecycle.py — shared orchestration lifecycle service.

ARCH-ORCH-003: consolidates the run creation/rollback, lock handling, batch
flush/RSS guard, community refresh, workspace-manifest emission, completion-hit
merge, entity view projections, dependency logging, and run-finalization blocks
used by build, patch, plugins_apply, export, load, gc, communities_apply and
refine_apply.
"""

from __future__ import annotations

import gc
import json
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from batho.orchestrator.shared import (
    ensure_agent_layout_best_effort,
    plugin_report_payload,
    stale_community_review_payload,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.lifecycle")


# ---------------------------------------------------------------------------
# Shared lifecycle helpers (ARCH-ORCH-003)
# ---------------------------------------------------------------------------


class LockContendedError(RuntimeError):
    """The repository mutation lock is held by another process/thread."""


@dataclass(frozen=True, slots=True)
class RunHandle:
    """Identity and git provenance of a newly created run row."""

    run_uuid: str
    internal_id: int
    git_commit: str | None = None
    git_branch: str | None = None


@dataclass(frozen=True, slots=True)
class CommunityRefreshOutcome:
    """Result of a shared community detect -> carry -> replay -> commit pass."""

    applied: bool
    stale: bool = False
    communities: int = 0
    row_count: int = 0
    labels_carried: int = 0
    duration_ms: float = 0.0
    error: str = ""


def open_repo_lock(root: Path) -> Any:
    """Create the canonical repo lock object (writer layout ensured)."""
    from batho.modules.storage.arrow_bundle.paths import batho_lock_path
    from batho.utils.file_io import InterProcessLock

    lock_path = batho_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    return InterProcessLock(lock_path)


def try_acquire_repo_lock(root: Path) -> tuple[Any | None, str]:
    """Acquire the repo lock, returning ``(lock, "")`` or ``(None, error)``."""
    lock = open_repo_lock(root)
    try:
        lock.__enter__()
    except RuntimeError as exc:
        return None, str(exc)
    return lock, ""


@contextmanager
def repo_mutation_lock(root: Path) -> Iterator[Any]:
    """Context manager acquiring the canonical repo mutation lock."""
    lock = open_repo_lock(root)
    try:
        lock.__enter__()
    except RuntimeError as exc:
        raise LockContendedError(str(exc)) from None
    try:
        yield lock
    finally:
        lock.__exit__(None, None, None)


def generate_run_id(prefix: str) -> str:
    """Generate a unique run ID: ``<prefix>_<timestamp>_<short uuid>``."""
    return f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}"


def estimate_batch_size_bytes(batch_item: dict) -> int:
    """Estimate the size of a batch item in bytes for persistence."""
    if batch_item.get("_use_precompiled"):
        return (
            len(batch_item.get("agent_blob", b""))
            + len(batch_item.get("storage_blob", b""))
            + len(batch_item.get("rels_blob", b""))
        )
    try:
        import orjson

        dumps: Callable[[Any], bytes] = orjson.dumps
    except ImportError:

        def dumps(value: Any) -> bytes:
            return json.dumps(value).encode("utf-8")

    size = 0
    if "agent_view_data" in batch_item:
        size += len(dumps(batch_item["agent_view_data"]))
    if "storage_delta_data" in batch_item:
        size += len(dumps(batch_item["storage_delta_data"]))
    if "relationships_data" in batch_item:
        size += len(dumps(batch_item["relationships_data"]))
    return size


def flush_batch_with_rss_guard(
    flush: Callable[[], None],
    *,
    count: int,
    current_bytes: int,
    batch_size: int,
    bytes_threshold: int,
    rss_flush_threshold_mb: float,
) -> bool:
    """Flush a pending batch when count, byte, or RSS thresholds require it."""
    from batho.utils.memory_monitor import get_rss_mb, should_flush_for_memory

    should_rss_flush = should_flush_for_memory(rss_flush_threshold_mb)
    if not (
        count >= batch_size or current_bytes >= bytes_threshold or should_rss_flush
    ):
        return False
    rss_before = get_rss_mb() if should_rss_flush else 0.0
    flush()
    if not should_rss_flush:
        return True
    gc.collect()
    rss_after = get_rss_mb()
    recovered = round(rss_before - rss_after, 1)
    if recovered < 0:
        LOGGER.warning(
            "rss_flush_released_memory",
            rss_before_mb=round(rss_before, 1),
            rss_after_mb=round(rss_after, 1),
            recovered_mb=recovered,
            warning="gc.collect increased RSS; memory pressure may persist",
        )
    elif recovered > 0:
        LOGGER.info(
            "rss_flush_released_memory",
            rss_before_mb=round(rss_before, 1),
            rss_after_mb=round(rss_after, 1),
            recovered_mb=recovered,
        )
    return True


def resolve_ast_cache_dir(
    cfg: Any, root: Path, *, enabled: bool | None = None
) -> str | None:
    """Resolve the extraction AST cache directory from root-keyed config."""
    if enabled is None:
        extraction_cfg = cfg.get("extraction", {}) or {}
        if hasattr(extraction_cfg, "model_dump"):
            extraction_cfg = extraction_cfg.model_dump()
        cache_cfg = extraction_cfg.get("cache", {}) or {}
        enabled = bool(cache_cfg.get("enabled", True))
    if not enabled:
        return None
    paths_cfg = cfg.get("paths", {}) or {}
    if hasattr(paths_cfg, "model_dump"):
        paths_cfg = paths_cfg.model_dump()
    cache_dir = paths_cfg.get("cache_dir")
    if cache_dir:
        return str(Path(cache_dir))
    return str(root / ".batho" / "cache")


def apply_bsg_runtime_overrides(
    bsg_cfg: dict[str, Any],
    bundle_dir: Path,
    *,
    max_workers: int | None = None,
) -> dict[str, Any]:
    """Apply cache-path and worker-count runtime overrides to BSG config."""
    resolved = dict(bsg_cfg)
    cache_cfg = dict(resolved.get("cache") or {})
    cache_cfg["enabled"] = True
    cache_cfg["path"] = str(bundle_dir)
    resolved["cache"] = cache_cfg
    if max_workers:
        parallel_cfg = dict(resolved.get("parallel") or {})
        parallel_cfg["max_workers"] = max_workers
        resolved["parallel"] = parallel_cfg
    return resolved


def log_effective_memory_config(memory_cfg: Any) -> float:
    """Log the effective memory thresholds; return the RSS flush threshold."""
    rss_flush_threshold_mb = float(memory_cfg.get("rss_flush_threshold_mb", 1000.0))
    LOGGER.info(
        "effective_memory_config",
        warning_threshold_mb=memory_cfg.get("warning_threshold_mb", 800.0),
        critical_threshold_mb=memory_cfg.get("critical_threshold_mb", 1500.0),
        rss_flush_threshold_mb=rss_flush_threshold_mb,
        max_per_worker_mb=memory_cfg.get("max_per_worker_mb", 150.0),
    )
    return rss_flush_threshold_mb


def log_effective_community_detection_config(community_cfg: Any) -> None:
    """Log the effective community-detection thresholds."""
    LOGGER.info(
        "effective_community_detection_config",
        enabled=community_cfg.get("enabled", True),
        skip_threshold=community_cfg.get("skip_threshold", 200_000),
        sample_threshold=community_cfg.get("sample_threshold", 100_000),
    )


def log_dependency_gate_and_skips(dep_stats: Any) -> None:
    """Emit the shared dependency gate-drop and introspection-skip events."""
    if getattr(dep_stats, "deps_gate_dropped", 0):
        LOGGER.info(
            "dependency_gate_drops",
            dropped=dep_stats.deps_gate_dropped,
            hint="declared deps not in the popular DB were not attempted; set dependency.introspection.full_scan: true to attempt all declared deps",
        )
    if getattr(dep_stats, "deps_skipped_no_env", 0) or getattr(
        dep_stats, "deps_no_symbols", 0
    ):
        LOGGER.info(
            "dependency_introspection_skips",
            hint="create the missing environment (e.g. python -m venv .venv, npm install) and re-run to introspect these deps",
            skipped_no_env=dep_stats.deps_skipped_no_env,
            no_symbols=dep_stats.deps_no_symbols,
        )


def emit_workspace_manifests(
    db: Any, root: Path, run_uuid: str, dep_indexer: Any
) -> int:
    """Persist workspace manifest rows from the dependency indexer's parse."""
    try:
        from batho.modules.dependency import build_workspace_manifest_rows
        from batho.modules.storage.arrow_bundle.schemas import (
            WORKSPACE_MANIFESTS_SCHEMA,
        )

        ws_rows = build_workspace_manifest_rows(
            root, deps=getattr(dep_indexer, "manifest_deps", None)
        )
        if ws_rows:
            db.commit_simple_table(
                "workspace_manifests",
                ws_rows,
                WORKSPACE_MANIFESTS_SCHEMA,
                run_uuid,
            )
            return len(ws_rows)
    except Exception as exc:
        LOGGER.warning("workspace_manifests_emit_failed", error=str(exc))
    return 0


def merge_completion_hits(
    rule_stats_payload: dict[str, Any] | None,
    cp_hits: dict[str, int] | None,
    cp_plugins: dict[str, str] | None,
) -> dict[str, Any] | None:
    """Merge post-extraction completion-pass hits into worker rule stats."""
    if not rule_stats_payload or not cp_hits:
        return rule_stats_payload
    cp_plugins = cp_plugins or {}
    merged_rule_hits = dict(rule_stats_payload.get("rule_hits") or {})
    merged_perf = {
        k: dict(v) for k, v in (rule_stats_payload.get("rule_perf") or {}).items()
    }
    merged_plugin_hits = dict(rule_stats_payload.get("plugin_hits") or {})
    for rule_name, count in cp_hits.items():
        merged_rule_hits[rule_name] = merged_rule_hits.get(rule_name, 0) + count
        row = merged_perf.setdefault(
            rule_name,
            {
                "plugin": cp_plugins.get(rule_name, ""),
                "hits": 0,
                "match_calls": 0,
                "total_ns": 0,
                "avg_ns": 0,
            },
        )
        if not row.get("plugin"):
            row["plugin"] = cp_plugins.get(rule_name, "")
        row["hits"] = int(row.get("hits") or 0) + count
        cp_plugin_id = cp_plugins.get(rule_name, "")
        if cp_plugin_id:
            merged_plugin_hits[cp_plugin_id] = (
                merged_plugin_hits.get(cp_plugin_id, 0) + count
            )
    return {
        **rule_stats_payload,
        "rule_hits": merged_rule_hits,
        "rule_perf": merged_perf,
        "plugin_hits": merged_plugin_hits,
    }


def project_agent_entities(entities: Any) -> list[dict[str, Any]]:
    """Project entities into the persisted agent-view entity shape."""
    projected: list[dict[str, Any]] = []
    for entity in entities:
        e_dict = entity.to_dict(view="agent") if hasattr(entity, "to_dict") else entity
        projected.append(
            {
                "id": e_dict.get("id"),
                "name": e_dict.get("name"),
                "type": e_dict.get("type") or e_dict.get("entity_type"),
                "start_line": e_dict.get("start_line"),
                "end_line": e_dict.get("end_line"),
                "signature": e_dict.get("signature"),
                "content_hash": (
                    getattr(entity, "content_hash", None)
                    or e_dict.get("content_hash", "")
                ),
                "metadata": e_dict.get("metadata"),
            }
        )
    return projected


def project_storage_delta_entities(entities: Any) -> list[dict[str, Any]]:
    """Project entities into the persisted storage-delta entity shape."""
    projected: list[dict[str, Any]] = []
    for entity in entities:
        e_dict = (
            entity.to_dict(view="storage") if hasattr(entity, "to_dict") else entity
        )
        projected.append(
            {
                "id": e_dict.get("id"),
                "raw_content": e_dict.get("raw_content"),
                "syntax_glue": {
                    "leading_whitespace": e_dict.get("leading_whitespace", ""),
                    "trailing_whitespace": e_dict.get("trailing_whitespace", ""),
                },
                "raw_bytes": e_dict.get("raw_bytes"),
                "start_byte": e_dict.get("start_byte"),
                "end_byte": e_dict.get("end_byte"),
                "parent_id": e_dict.get("parent_id"),
                "ast_node_type": e_dict.get("ast_node_type"),
                "children_order": e_dict.get("children_order"),
                "metadata": e_dict.get("metadata"),
                "content_hash": e_dict.get("content_hash"),
            }
        )
    return projected


def dependency_edge_lists(
    bsg_map: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build the deterministic dependency + reverse-dependency view lists."""
    deps_list: list[dict[str, Any]] = []
    for file_path in sorted(bsg_map.dependencies.keys()):
        targets = bsg_map.dependencies[file_path]
        if targets:
            deps_list.append(
                {
                    "file": file_path,
                    "depends_on": sorted(targets),
                    "dependency_count": len(targets),
                }
            )
    rdeps: dict[str, list[str]] = {}
    for file_path, targets in bsg_map.dependencies.items():
        for target in targets:
            rdeps.setdefault(target, []).append(file_path)
    reverse_dependencies = [
        {"file": target, "required_by": sorted(sources)}
        for target, sources in sorted(rdeps.items())
    ]
    return deps_list, reverse_dependencies


def load_communities_graph_from_artifact(db: Any, root: Path) -> Any:
    """Rehydrate the persisted entity/relationship graph for community refresh."""
    from types import SimpleNamespace

    from batho.core.schemas import EntityType, RelationshipType, build_relationship_id
    from batho.modules.graph.builder.codegraph import InMemoryGraph

    db.invalidate_reader()
    agent_table = db.read_table("agent_views")
    rels_table = db.read_table("rels_views")
    tracking = db.get_all_file_tracking()
    file_id_to_path = {v.get("file_id"): k for k, v in tracking.items()}

    entities: dict[str, Any] = {}
    if agent_table.num_rows > 0:
        for row in agent_table.to_pylist():
            eid = row.get("entity_id", "")
            try:
                etype = EntityType[row.get("entity_type", "EXTERNAL_SYMBOL")]
            except KeyError:
                etype = EntityType.EXTERNAL_SYMBOL
            try:
                meta = json.loads(row.get("metadata_json") or "") or {}
            except (TypeError, ValueError):
                meta = {}
            rel = file_id_to_path.get(row.get("file_id", -1), "")
            entities[eid] = SimpleNamespace(
                id=eid,
                name=row.get("name", ""),
                file=str((root / rel).resolve()) if rel else "",
                type=etype,
                signature=row.get("signature"),
                fqn=row.get("fqn"),
                is_exported=row.get("is_exported", False),
                metadata=meta,
            )

    relationships: list[Any] = []
    if rels_table.num_rows > 0:
        for row in rels_table.to_pylist():
            try:
                rtype = RelationshipType[row.get("relation_type", "")]
            except KeyError:
                continue
            relationships.append(
                SimpleNamespace(
                    id=build_relationship_id(
                        row.get("source_id", ""),
                        row.get("target_id", ""),
                        rtype.name,
                    ),
                    source_id=row.get("source_id", ""),
                    target_id=row.get("target_id", ""),
                    type=rtype,
                    confidence=row.get("confidence"),
                )
            )
    return InMemoryGraph(entities=entities, relationships=relationships)


def _carry_forward_community_labels(
    db: Any,
    comm_rows: list[dict[str, Any]],
    graph: Any,
    community_cfg: Any,
    *,
    guard_empty_previous: bool,
) -> int:
    from batho.modules.graph.community_labels import carry_forward_labels
    from batho.modules.storage.arrow_bundle.writer import read_ipc_table

    prev_comm_path = db.active_table_path("communities")
    if prev_comm_path is None:
        prev_rows: list[dict[str, Any]] = []
    elif guard_empty_previous and prev_comm_path.stat().st_size < 8:
        prev_rows = []
    else:
        prev_rows = read_ipc_table(prev_comm_path).to_pylist()
    max_card = int(community_cfg.get("max_card_tokens", 200))
    return carry_forward_labels(comm_rows, prev_rows, graph, max_card)


def refresh_communities(
    db: Any,
    graph_source: Any,
    bundle_dir: Path,
    community_cfg: Any,
    *,
    run_uuid: str | None,
    failed_event: str,
    stale_reason: str,
    carry_event: str = "community_labels_carried",
    isolate_carry_errors: bool = True,
    guard_empty_previous: bool = False,
) -> CommunityRefreshOutcome:
    """Detect communities, carry labels, replay journal, commit, mark stale."""
    t_comm_0 = time.monotonic()
    try:
        graph = graph_source() if callable(graph_source) else graph_source
        from batho.modules.graph.community import (
            communities_to_rows,
            detect_communities,
        )
        from batho.modules.storage.arrow_bundle.schemas import COMMUNITIES_SCHEMA

        communities = detect_communities(graph, community_cfg)
        comm_rows = communities_to_rows(communities)
        if isolate_carry_errors:
            try:
                carried = _carry_forward_community_labels(
                    db,
                    comm_rows,
                    graph,
                    community_cfg,
                    guard_empty_previous=guard_empty_previous,
                )
            except Exception as exc:
                LOGGER.warning("community_labels_carry_failed", error=str(exc))
                carried = 0
        else:
            carried = _carry_forward_community_labels(
                db,
                comm_rows,
                graph,
                community_cfg,
                guard_empty_previous=guard_empty_previous,
            )
        if carried:
            LOGGER.info(carry_event, carried=carried)
        try:
            from batho.modules.graph.community_replay import replay_from_journal

            replay_from_journal(comm_rows, bundle_dir, community_cfg, graph)
        except Exception as exc:
            LOGGER.warning("refinement_replay_wiring_failed", error=str(exc))
        db.commit_simple_table("communities", comm_rows, COMMUNITIES_SCHEMA, run_uuid)
        duration_ms = (time.monotonic() - t_comm_0) * 1000
        return CommunityRefreshOutcome(
            applied=True,
            communities=len(communities),
            row_count=len(comm_rows),
            labels_carried=carried,
            duration_ms=duration_ms,
        )
    except Exception as exc:
        LOGGER.warning(failed_event, error=str(exc))
        stale_comm_path = db.active_table_path("communities")
        stale = stale_comm_path is not None
        if stale:
            LOGGER.warning(
                "communities_ipc_stale",
                path=str(stale_comm_path),
                reason=stale_reason,
            )
        return CommunityRefreshOutcome(applied=False, stale=stale, error=str(exc))


def create_run_handle(db: Any, run_uuid: str, root: Path) -> RunHandle:
    """Create a run row with git provenance captured from the repository."""
    from batho.modules.graph.incremental import (
        get_current_branch,
        get_head_commit,
        is_git_repo,
    )

    git_commit: str | None = None
    git_branch: str | None = None
    if is_git_repo(root):
        git_commit = get_head_commit(root)
        try:
            git_branch = get_current_branch(root)
        except Exception as exc:
            LOGGER.debug("run_branch_read_failed", root=str(root), error=str(exc))
    internal_id = db.create_run(
        run_uuid,
        root_path=str(root),
        git_commit=git_commit,
        git_branch=git_branch,
    )
    return RunHandle(
        run_uuid=run_uuid,
        internal_id=internal_id,
        git_commit=git_commit,
        git_branch=git_branch,
    )


def mark_run_failed(
    db: Any,
    run_uuid: str | None,
    error: Any,
    *,
    event: str = "run_fail_mark_failed",
) -> None:
    """Best-effort rollback of a created run row to status ``failed``."""
    if db is None or not run_uuid:
        return
    try:
        db.fail_run(run_uuid, error_message=str(error))
    except Exception as exc:
        LOGGER.warning(event, run_id=run_uuid, error=str(exc))


def cleanup_run_resources(
    *,
    graph: Any = None,
    store: Any = None,
    delta_store: Any = None,
    graph_event: str = "run_graph_close_failed",
    store_event: str = "run_store_cleanup_failed",
    delta_store_event: str = "run_delta_store_cleanup_failed",
) -> None:
    """Best-effort release of graph and scratch-store resources."""
    if graph is not None:
        try:
            graph.close()
        except Exception as exc:
            LOGGER.warning(graph_event, error=str(exc))
    if store is not None:
        try:
            store.cleanup_streams()
        except Exception as exc:
            LOGGER.warning(store_event, error=str(exc))
    if delta_store is not None:
        try:
            delta_store.cleanup_streams()
        except Exception as exc:
            LOGGER.warning(delta_store_event, error=str(exc))


def finalize_run_enrich(
    db: Any,
    run_internal_id: int,
    run_uuid: str,
    root: Path,
    *,
    artifacts: dict[str, Any],
    rule_stats_payload: dict[str, Any] | None = None,
    entity_count: int | None = None,
    preloaded: Any = None,
    communities_stale: bool = False,
    plugin_host: Any = None,
    telemetry: dict[str, Any] | None = None,
    plugin_report: Any = None,
    report_context_overview: dict[str, Any] | None = None,
    blob_config: Any = None,
) -> dict[str, Any]:
    """Collect enrich artifacts, finalize the run row, write reports + layout."""
    from batho.modules.enrich import collect_enrich_artifacts, write_enrich_reports

    enrich = collect_enrich_artifacts(
        db,
        run_internal_id,
        run_uuid,
        root,
        rule_stats_payload=rule_stats_payload,
        entity_count=entity_count,
        preloaded=preloaded,
    )
    if communities_stale:
        enrich["community_review"] = stale_community_review_payload(db, root)
    if plugin_host is not None and telemetry is not None:
        resolved_plugin_report = plugin_report_payload(plugin_host, telemetry)
    else:
        resolved_plugin_report = plugin_report
    context_overview = (
        report_context_overview
        if report_context_overview is not None
        else artifacts.get("context_overview")
    )
    db.finalize_run_artifacts(
        run_internal_id,
        artifacts={
            **artifacts,
            "plugin_report": resolved_plugin_report,
            **enrich,
        },
        blob_config=blob_config,
    )
    write_enrich_reports(
        root,
        profile=enrich.get("enrich_profile"),
        score=enrich.get("enrich_score"),
        community_review=enrich.get("community_review"),
        context_overview=context_overview,
        plugin_report=resolved_plugin_report,
        refinement_score=enrich.get("refinement_score"),
    )
    ensure_agent_layout_best_effort(root)
    return enrich
