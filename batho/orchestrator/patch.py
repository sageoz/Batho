"""Orchestrator for `batho patch` — incremental index update (v3.0).

Uses native hash-based change detection against the file_tracking table.
Git is no longer used for change detection; it is only captured for metadata.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from batho.core.config import get_config_for_root, set_active_root
from batho.modules.compression.bsg_map import BSGMap
from batho.modules.storage.arrow_bundle.incremental import FileChangeType
from batho.orchestrator.lifecycle import (
    apply_bsg_runtime_overrides,
    cleanup_run_resources,
    create_run_handle,
    emit_workspace_manifests,
    estimate_batch_size_bytes,
    finalize_run_enrich,
    flush_batch_with_rss_guard,
    generate_run_id,
    load_communities_graph_from_artifact,
    log_dependency_gate_and_skips,
    log_effective_community_detection_config,
    log_effective_memory_config,
    mark_run_failed,
    merge_completion_hits,
    open_repo_lock,
    project_agent_entities,
    project_storage_delta_entities,
    refresh_communities,
    resolve_ast_cache_dir,
)
from batho.orchestrator.shared import (
    apply_no_plugins_env,
    clear_communities_ipc,
    compute_run_metrics,
    decode_precompiled_batch,
)
from batho.utils.hash import compute_file_hash
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.patch")


@dataclass
class FileChange:
    path: str
    change_type: str
    old_hash: str | None = None
    new_hash: str | None = None


def _filter_legacy_hash_diffs(
    old_entities: list[Any],
    new_entities: list[Any],
    node_diffs: list[Any],
    *,
    old_file_hash: str | None = None,
) -> list[Any]:
    """Drop content_hash-only diffs caused by legacy file-level agent hashes.

    Older artifacts stamped every agent_views row with the file-level
    content_hash instead of the entity's own hash. When the old rows share
    that single file-level value and the new rows carry per-entity hashes, a
    naive diff reports every entity as modified with only ``content_hash``
    changed. Real tracked-field changes still pass through untouched.
    """
    if not node_diffs:
        return node_diffs
    old_hashes: set[str] = set()
    for ent in old_entities:
        value = (
            ent.get("content_hash")
            if isinstance(ent, dict)
            else getattr(ent, "content_hash", None)
        )
        if value:
            old_hashes.add(str(value))
    if len(old_hashes) != 1:
        return node_diffs
    old_hash = next(iter(old_hashes))
    if old_file_hash and old_hash != str(old_file_hash):
        return node_diffs
    new_hashes: set[str] = set()
    for ent in new_entities:
        value = (
            ent.get("content_hash")
            if isinstance(ent, dict)
            else getattr(ent, "content_hash", None)
        )
        if value:
            new_hashes.add(str(value))
    if not new_hashes or new_hashes == {old_hash}:
        return node_diffs
    return [
        diff
        for diff in node_diffs
        if not (
            getattr(diff, "change_kind", "") == "modified"
            and set((getattr(diff, "changed_fields", None) or {}).keys())
            == {"content_hash"}
        )
    ]


@dataclass
class PatchOptions:
    """Configuration for a patch run."""

    root: Path
    verbose: bool = False
    max_file_size_kb: int | None = None
    # Accepted for API symmetry with build. Patch always uses the in-memory
    # graph backend internally; a warning is logged when set to anything else.
    graph_backend: str | None = None
    no_progress: bool | None = (
        None  # None = resolve from env/config; True/False = explicit
    )
    # T23: API symmetry with build — run with compiled-in fallbacks, no
    # plugin fingerprint recorded.
    no_plugins: bool = False


@dataclass
class PatchResult:
    """Outcome of a patch run."""

    success: bool
    run_id: str = ""
    base_snapshot_id: str = ""
    new_snapshot_id: str = ""
    changes_applied: int = 0
    added: int = 0
    modified: int = 0
    deleted: int = 0
    entity_count: int = 0
    relationship_count: int = 0
    duration_ms: int = 0
    warnings: list[str] = field(default_factory=list)
    nodes_added: int = 0
    nodes_removed: int = 0
    nodes_modified: int = 0
    nodes_renamed: int = 0


_MANIFEST_FILES = [
    "pyproject.toml",
    "setup.cfg",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
]

# Gradle manifest patterns (searched via ManifestParser.find_manifests).
_GRADLE_PATTERNS = ["build.gradle", "build.gradle.kts"]


def _compute_manifests_hash(root: Path) -> str:
    """Hash all manifest files that ManifestParser would parse.

    Uses the same public discovery API as the dependency indexer
    (``ManifestParser.find_manifests``) so nested manifests (e.g.
    subdir/Cargo.toml in a Rust workspace) are included in the cache key.
    Without this, modifying a nested manifest without changing any root-level
    manifest would produce a stale cache hit.
    """
    from batho.modules.dependency.manifest_parser import ManifestParser

    h = hashlib.sha256()
    # Pattern-based manifests: root + nested (up to _MAX_SEARCH_DEPTH)
    for pattern in _MANIFEST_FILES + _GRADLE_PATTERNS:
        for path in ManifestParser.find_manifests(root, pattern):
            try:
                rel = str(path.relative_to(root))
            except ValueError:
                rel = str(path)
            h.update(rel.encode())
            h.update(path.read_bytes())
    # Requirements files: root-level glob (matches parse_manifests behavior)
    for req in root.glob("requirements*.txt"):
        h.update(req.name.encode())
        h.update(req.read_bytes())
    return h.hexdigest()


def _serialize_scope_manager_to_ipc(sm: Any, path: Path) -> None:
    """Serialize ScopeManager global symbols to Arrow IPC file."""
    from batho.modules.storage.arrow_bundle.schemas import SCOPE_MANAGER_CACHE_SCHEMA
    from batho.modules.storage.arrow_bundle.writer import write_simple_ipc

    data = sm.get_global_symbols()
    rows = []
    for partition, symbols_map in data.items():
        for name, info in symbols_map.items():
            rows.append(
                {
                    "partition": partition,
                    "name": name,
                    "symbol_id": info["symbol_id"],
                    "symbol_type": info["symbol_type"],
                    "scope_path": info["scope_path"],
                    "is_external": info.get("is_external", False),
                    "is_heuristic": info.get("is_heuristic", False),
                }
            )
    write_simple_ipc(rows, SCOPE_MANAGER_CACHE_SCHEMA, path)


def _deserialize_scope_manager_from_table(table: Any) -> dict:
    """Reconstruct nested global symbols dict from Arrow IPC table rows."""
    result: dict[str, dict[str, dict[str, Any]]] = {}
    if table.num_rows == 0:
        return result
    for row in table.to_pylist():
        partition = row["partition"]
        name = row["name"]
        if partition not in result:
            result[partition] = {}
        result[partition][name] = {
            "symbol_id": row["symbol_id"],
            "symbol_type": row["symbol_type"],
            "scope_path": row["scope_path"],
            "is_external": row["is_external"],
            "is_heuristic": row["is_heuristic"],
        }
    return result


def _load_project_scope_from_store(
    db: Any,
    changed_file_paths: set[str],
) -> Any:
    """Load project symbols from the base run's artifact store into a ScopeManager.

    Excludes unresolved/stub entities (legacy ``UNRESOLVED`` rows and
    ``unresolved:``-prefixed contextual stubs), external symbols (registered
    via the external path), and entities from files being patched (those will
    be re-extracted from the changed files and would otherwise shadow the
    freshly-parsed symbols).

    Args:
        db: Open ArrowBundle instance for the base run.
        changed_file_paths: Set of repo-relative paths being patched in
            this run. Their stale symbols are skipped.

    Returns:
        A populated ScopeManager. Empty if no entities are available.
    """
    from batho.modules.extraction.scope_manager import ScopeManager

    scope = ScopeManager()

    # Build file_id → file_path mapping from the tracking table
    tracking = db.get_all_file_tracking()
    file_id_to_path: dict[Any, str] = {v.get("file_id"): k for k, v in tracking.items()}

    # Identify file_ids for changed files so we can skip their stale symbols.
    # The changed files will be re-parsed and their new symbols are added to
    # the in-flight ScopeManager by build_graph(); keeping stale entries here
    # would risk resolving stubs against deleted/renamed entities.
    changed_file_ids: set[Any] = {
        v.get("file_id") for fp, v in tracking.items() if fp in changed_file_paths
    }

    # Read all entities from agent_views (already scoped to the active run)
    db.invalidate_reader()
    agent_table = db.read_table("agent_views")
    if agent_table.num_rows == 0:
        return scope

    # Filter the table in Arrow before converting to Python rows. This avoids
    # materializing the full agent table when only unchanged project symbols
    # are needed for stub resolution.
    #
    # Excludes, in order: legacy UNRESOLVED rows; contextual stubs (T13+ store
    # them as EXTERNAL_SYMBOL with an `unresolved:` entity_id prefix — they
    # must never enter the symbol table or exact_match resolves stubs to
    # stubs); and rows from files being patched (stale symbols).
    import pyarrow as pa
    import pyarrow.compute as pc

    not_unresolved = pc.invert(pc.equal(agent_table["entity_type"], "UNRESOLVED"))
    not_stub = pc.invert(pc.starts_with(agent_table["entity_id"], "unresolved:"))
    base_mask = pc.and_(not_unresolved, not_stub)
    if changed_file_ids:
        file_id_type = agent_table.schema.field("file_id").type
        changed_array = pa.array(list(changed_file_ids), type=file_id_type)
        not_changed = pc.invert(pc.is_in(agent_table["file_id"], changed_array))
        mask = pc.and_(base_mask, not_changed)
    else:
        mask = base_mask

    filtered = agent_table.filter(mask)
    project_entries: list[tuple[str, str, str, str]] = []
    for row in filtered.to_pylist():
        entity_name = row.get("name", "")
        entity_id = row.get("entity_id", "")
        file_path = file_id_to_path.get(row.get("file_id"), "")
        entity_type = row.get("entity_type", "")

        if not entity_name or not entity_id:
            continue

        # Externals (stdlib / resolved third-party symbols) materialize under
        # the synthetic `__external_symbols__` / `.` pseudo-files. Registering
        # them as project symbols breaks the "project beats external" rule in
        # ScopeManager.resolve_symbol, so they ride the external path instead.
        if (
            file_path in ("", ".", "__external_symbols__")
            or entity_type == "EXTERNAL_SYMBOL"
        ):
            scope.add_external_symbol(
                name=entity_name,
                symbol_id=entity_id,
                symbol_type=entity_type,
            )
            continue

        project_entries.append((entity_name, entity_id, entity_type, file_path))

    scope.define_global_symbols_qualified_bulk(project_entries)
    return scope


def run_patch(options: PatchOptions) -> PatchResult:
    """Incremental patch of an existing .batho artifact bundle."""
    apply_no_plugins_env(getattr(options, "no_plugins", False))
    from batho.modules.storage.arrow_bundle import get_bundle, resolve_bundle_dir
    from batho.modules.storage.arrow_bundle.incremental import IncrementalEngine

    t0 = time.monotonic()
    root = options.root.resolve()

    if options.graph_backend and options.graph_backend != "in-memory":
        LOGGER.warning(
            "patch_ignoring_graph_backend",
            requested=options.graph_backend,
            reason="patch always uses in-memory; Arrow is build-only",
        )

    if not root.exists():
        return PatchResult(
            success=False,
            warnings=[f"Repository root does not exist: {root}"],
        )
    if not root.is_dir():
        return PatchResult(
            success=False,
            warnings=[f"Repository root is not a directory: {root}"],
        )

    set_active_root(root)
    # Package boundaries can move between runs (new/removed __init__.py,
    # manifest edits) — reset process-global extraction caches up front so
    # no consumer can be skipped by a scope-load failure downstream.
    from batho.modules.extraction.package_roots import (
        reset_caches as _reset_package_roots,
    )

    _reset_package_roots()
    bundle_dir = resolve_bundle_dir(root)
    meta_path = bundle_dir / "meta.json"

    if not meta_path.exists():
        msg = f"No artifact bundle found at {root}. Run: batho build --root {root}"
        LOGGER.error("patch_failed_no_bundle", root=str(root))
        return PatchResult(success=False, warnings=[msg])

    db = None
    run_uuid = ""
    base_run_uuid = ""
    store = None
    delta_store = None
    progress_engine = None
    try:
        batho_dir = root / ".batho"
        lock = open_repo_lock(root)
        with lock:

            db = get_bundle(root)
            base_run_uuid = db.get_latest_run_id() or ""
            if not base_run_uuid:
                msg = f"No completed run found. Run: batho build --root {root}"
                LOGGER.error("patch_failed_no_run", root=str(root))
                return PatchResult(success=False, warnings=[msg])

            base_run_internal_id = db.get_run_internal_id(base_run_uuid)
            cfg = get_config_for_root(root)
            _cp_hits_total: dict = {}
            _cp_plugins: dict = {}
            memory_cfg = cfg.get("memory", {})
            community_cfg = cfg.get("community_detection", {})

            # --- Plugin host + fingerprint drift (T22/T23, spec §4.4/§9) ---
            # Patch extraction must use the same plugin path as build, and the
            # plugin-set fingerprint feeds the AST cache variant (T15) so a
            # changed plugin set invalidates stale hook-derived entries.
            plugins_cfg = cfg.get("plugins", {})
            if isinstance(plugins_cfg, BaseModel):
                plugins_cfg = plugins_cfg.model_dump()
            plugin_host = None
            current_plugin_fingerprint: str | None = None
            plugin_fingerprint_drift = False
            prev_plugin_fingerprint: str | None = None
            try:
                from batho_plugin import PluginLoadError, load_host
                from batho_plugin.fingerprint import fingerprint_from_host

                plugin_host = load_host(
                    config={"plugins": plugins_cfg},
                    no_plugins=getattr(options, "no_plugins", False),
                )
                if plugin_host is not None and plugin_host.plugin_ids:
                    current_plugin_fingerprint = fingerprint_from_host(plugin_host)
            except PluginLoadError as exc:
                guidance = (
                    f"Plugin host failed to load: {exc}\n"
                    "Fix the core pack (sdk/batho_plugin/core/) — patch requires "
                    "the same plugin environment as build."
                )
                LOGGER.error("patch_plugin_host_failed", error=str(exc))
                return PatchResult(
                    success=False, warnings=["plugin_host_failed", guidance]
                )
            try:
                base_artifacts = db.get_run_artifacts(base_run_internal_id)
                if base_artifacts:
                    prev_plugin_fingerprint = (
                        base_artifacts.get("telemetry_metrics") or {}
                    ).get("plugin_fingerprint")
            except Exception as exc:
                LOGGER.warning("patch_plugin_fingerprint_read_failed", error=str(exc))
            plugin_fingerprint_drift = bool(
                current_plugin_fingerprint != prev_plugin_fingerprint
                and (current_plugin_fingerprint or prev_plugin_fingerprint)
            )
            reextract_on_drift = bool(plugins_cfg.get("reextract_on_drift", True))
            if plugin_fingerprint_drift:
                LOGGER.warning(
                    "patch_plugin_fingerprint_drift",
                    artifact=prev_plugin_fingerprint,
                    current=current_plugin_fingerprint,
                )

            from batho.utils.progress import ProgressEngine, ProgressGate

            progress_engine = ProgressEngine(
                gate=ProgressGate(
                    quiet=bool((cfg.get("logging") or {}).get("quiet", False)),
                    no_progress=options.no_progress or False,
                ),
                config=cfg.get("progress"),
            )

            rss_flush_threshold_mb = log_effective_memory_config(memory_cfg)
            log_effective_community_detection_config(community_cfg)

            max_file_size_kb = options.max_file_size_kb or cfg.get("indexer", {}).get(
                "max_file_size_kb", 500
            )

            # --- Detect changes natively (Batho's Local Git Model) ---
            strict_hashing = bool(cfg.get("indexer", {}).get("strict_hashing", False))

            # Change detection must see the same files the build indexes: honor
            # indexer.ignore_defaults / ignore_patterns / ignore_files /
            # default_patterns_file, mirroring the build's load_ignore_spec call.
            from batho.utils.ignore import load_ignore_spec

            indexer_cfg = cfg.get("indexer", {})
            patch_ignore_spec = load_ignore_spec(
                root,
                extra_patterns=indexer_cfg.get("ignore_patterns"),
                ignore_files=indexer_cfg.get("ignore_files"),
                default_patterns_file=indexer_cfg.get("default_patterns_file"),
                use_defaults=indexer_cfg.get("ignore_defaults", True),
            )

            incremental_engine = IncrementalEngine(db, base_run_uuid)
            ph_detect = progress_engine.open_phase("detect", unit="changes")
            changes = incremental_engine.scan_changes(
                root=root,
                max_file_size_kb=max_file_size_kb,
                strict_hashing=strict_hashing,
                ignore_spec=patch_ignore_spec,
            )
            ph_detect.close()

            # --- Plugin-fingerprint drift escalation ---
            drift_escalated = False
            if plugin_fingerprint_drift:
                tracked_rows: dict[str, Any] = {}
                tracking_read_failed = False
                if reextract_on_drift:
                    try:
                        tracked_rows = db.get_all_file_tracking()
                    except Exception as exc:
                        tracking_read_failed = True
                        LOGGER.warning(
                            "patch_drift_tracking_read_failed", error=str(exc)
                        )
                drift_escalated = bool(tracked_rows)
                drift_msg = (
                    "plugin_fingerprint_drift: artifact="
                    f"{prev_plugin_fingerprint or 'none'} current="
                    f"{current_plugin_fingerprint or 'none'}"
                )
                if drift_escalated:
                    from batho.utils.ignore import should_ignore_path

                    scanned_paths = {c.path for c in changes}
                    known_hashes = db.get_all_file_hashes()
                    synthesized = 0
                    for p in sorted(tracked_rows):
                        if p in scanned_paths:
                            continue
                        # Containment: reject absolute paths and any relative path
                        # that resolves outside the repository root.
                        if Path(p).is_absolute():
                            LOGGER.warning(
                                "patch_drift_path_skipped", path=p, reason="absolute"
                            )
                            continue
                        try:
                            resolved = (root / p).resolve()
                            resolved.relative_to(root)
                        except (OSError, RuntimeError, ValueError) as exc:
                            LOGGER.warning(
                                "patch_drift_path_skipped", path=p, reason=str(exc)
                            )
                            continue
                        if not resolved.is_file():
                            continue
                        if should_ignore_path(
                            resolved, root, patch_ignore_spec, include_hidden=True
                        ):
                            continue
                        ctype = (
                            FileChangeType.MODIFIED
                            if known_hashes.get(p)
                            else FileChangeType.ADDED
                        )
                        changes.append(FileChange(path=p, change_type=ctype))
                        synthesized += 1
                    LOGGER.warning(
                        "patch_drift_escalation",
                        tracked=len(tracked_rows),
                        scanned=len(scanned_paths),
                        synthesized=synthesized,
                    )
                    drift_msg += (
                        "; escalating to full re-extraction "
                        f"({len(changes)} files queued: {synthesized} escalated + "
                        f"{len(scanned_paths)} scanned)"
                    )
                elif tracking_read_failed:
                    drift_msg += (
                        "; tracked-file list unavailable — only scanned changes "
                        "are re-extracted"
                    )
                else:
                    drift_msg += (
                        "; AST cache entries keyed by the old fingerprint miss — "
                        "affected files are re-extracted"
                    )
                    if not reextract_on_drift:
                        drift_msg += " (plugins.reextract_on_drift disabled)"

            if not changes:
                LOGGER.info("patch_no_changes", root=str(root))
                _warnings = ["No changes detected since last build/patch"]
                if plugin_fingerprint_drift:
                    _warnings.append(drift_msg)
                return PatchResult(
                    success=True,
                    base_snapshot_id=base_run_uuid,
                    warnings=_warnings,
                )

            # --- Create new run ---
            run_uuid = generate_run_id("patch")
            run_handle = create_run_handle(db, run_uuid, root)
            git_commit = run_handle.git_commit
            git_branch = run_handle.git_branch
            run_internal_id = run_handle.internal_id
            LOGGER.info(
                "patch_started", root=str(root), run_id=run_uuid, base_run=base_run_uuid
            )

            from batho.modules.storage.arrow_store import BsgScratchStore

            batho_dir = root / ".batho"

            # --- Blob-level copy-on-write for unchanged files ---
            # INVARIANT: c.path must be a relative path (relative to root)
            changed_file_paths = {c.path for c in changes}
            for _p in changed_file_paths:
                if Path(_p).is_absolute():
                    raise ValueError(
                        f"FileChange.path must be relative to root, got absolute: {_p!r}"
                    )

            # Open BSG scratch store for patch (Arrow store, unchanged from before)
            store, delta_store = BsgScratchStore.open_for_patch(
                batho_dir=batho_dir,
                new_run_uuid=run_uuid,
                new_run_internal_id=run_internal_id,
                changed_paths=changed_file_paths,
                db=None,
            )

            # --- Re-parse changed (non-deleted) files ---
            added_or_modified = [
                c for c in changes if c.change_type != FileChangeType.DELETED
            ]
            deleted = [c for c in changes if c.change_type == FileChangeType.DELETED]

            t_batch_prep_ms = 0.0
            t_batch_write_ms = 0.0
            new_entity_count = 0
            new_rel_count = 0
            nodes_added = 0
            nodes_removed = 0
            nodes_modified = 0
            nodes_renamed = 0
            indexer = None
            ph_persist = None

            if added_or_modified:
                raw_bsg_cfg = cfg.get("bsg", {}) or {}
                bsg_cache_enabled = bool(
                    (raw_bsg_cfg.get("cache") or {}).get("enabled", True)
                )
                bsg_cfg = apply_bsg_runtime_overrides(raw_bsg_cfg, bundle_dir)

                # --- Extraction AST cache configuration ---
                ast_cache_dir = resolve_ast_cache_dir(
                    cfg, root, enabled=bsg_cache_enabled
                )

                # --- Dependency Indexing (CDEU) for Patch ---
                # Cache ScopeManager across patches when manifests haven't changed.
                from batho.modules.dependency import DependencyIndexer
                from batho.modules.extraction.scope_manager import ScopeManager

                dep_scope_manager = ScopeManager()
                dep_cfg = cfg.get("dependency", {})
                if isinstance(dep_cfg, BaseModel):
                    dep_cfg = dep_cfg.model_dump()

                if dep_cfg.get("enabled", True):
                    manifest_hash = _compute_manifests_hash(root)
                    cache_ipc = batho_dir / "scope_manager_cache.ipc"
                    cache_meta = batho_dir / "scope_manager_cache.meta.json"

                    cache_hit = False
                    if cache_ipc.exists() and cache_meta.exists():
                        try:
                            cached_meta = json.loads(cache_meta.read_text())
                            if cached_meta.get("manifest_hash") == manifest_hash:
                                from batho.modules.storage.arrow_bundle.writer import (
                                    read_ipc_table,
                                )

                                table = read_ipc_table(cache_ipc)
                                data = _deserialize_scope_manager_from_table(table)
                                dep_scope_manager.load_global_symbols(data)
                                cache_hit = True
                                LOGGER.info(
                                    "scope_manager_loaded_from_cache",
                                    symbols=dep_scope_manager.global_symbol_count,
                                )
                        except Exception as exc:
                            LOGGER.warning(
                                "scope_manager_cache_load_failed", error=str(exc)
                            )

                    if not cache_hit:
                        dep_indexer = DependencyIndexer(
                            root=root,
                            scope_manager=dep_scope_manager,
                            cfg=dep_cfg,
                            cache_dir=cfg.get("paths", {}).get("cache_dir"),
                        )
                        dep_stats = dep_indexer.run()
                        log_dependency_gate_and_skips(dep_stats)
                        try:
                            # Atomic tmp + rename so readers never see a partial IPC file.
                            cache_ipc_tmp = batho_dir / "scope_manager_cache.tmp.ipc"
                            cache_meta_tmp = (
                                batho_dir / "scope_manager_cache.meta.json.tmp"
                            )
                            _serialize_scope_manager_to_ipc(
                                dep_scope_manager, cache_ipc_tmp
                            )
                            cache_meta_tmp.write_text(
                                json.dumps(
                                    {
                                        "manifest_hash": manifest_hash,
                                    }
                                )
                            )
                            cache_ipc_tmp.replace(cache_ipc)
                            cache_meta_tmp.replace(cache_meta)
                            LOGGER.info(
                                "scope_manager_cached",
                                symbols=dep_scope_manager.global_symbol_count,
                            )
                        except Exception as exc:
                            LOGGER.warning(
                                "scope_manager_cache_write_failed", error=str(exc)
                            )

                        # Manifest set changed → re-emit workspace_manifests table (T8)
                        emit_workspace_manifests(db, root, run_uuid, dep_indexer)

                # Load project symbols from the base run so that
                # resolve_contextual_stubs() can resolve cross-file references to
                # entities in unchanged files. Without this, refs to other project
                # files remain UNRESOLVED and the patched graph diverges from a
                # full rebuild (C13 patch-correctness gap).
                from batho.modules.graph.builder.codegraph import merge_external_scope

                try:
                    project_scope = _load_project_scope_from_store(
                        db, changed_file_paths
                    )
                    merge_external_scope(dep_scope_manager, project_scope)
                    LOGGER.info(
                        "project_scope_loaded",
                        symbols=project_scope.global_symbol_count,
                        changed_files_excluded=len(changed_file_paths),
                    )
                except Exception as exc:
                    LOGGER.warning("project_scope_load_failed", error=str(exc))

                from collections import defaultdict

                from batho.modules.graph.builder.codegraph import CodeGraphIndexer

                with CodeGraphIndexer(
                    cache_path=str(root), root=str(root), ast_cache_dir=ast_cache_dir
                ) as indexer:
                    # Invalidate AST cache for changed/deleted files in unified cache.
                    # Drift escalation re-extracts every tracked file — a wholesale
                    # clear is cheaper than N per-path deletions and also drops
                    # entries keyed under the old plugin fingerprint.
                    if drift_escalated:
                        try:
                            indexer.invalidate_ast_cache()
                        except Exception as exc:
                            LOGGER.warning(
                                "patch_ast_cache_invalidate_failed", error=str(exc)
                            )
                    else:
                        try:
                            indexer.invalidate_ast_cache(
                                [str(root / change.path) for change in changes]
                            )
                        except Exception as exc:
                            LOGGER.warning(
                                "patch_ast_cache_invalidate_failed", error=str(exc)
                            )
                    write_batch = []
                    current_batch_bytes = 0
                    unindexed_paths = set()

                    def _flush_write_batch() -> None:
                        nonlocal t_batch_write_ms
                        if not write_batch:
                            return
                        t_write_0 = time.monotonic()
                        db.insert_file_artifacts_batch(
                            run_internal_id,
                            write_batch,
                            store=store,
                            delta_store=delta_store,
                        )
                        t_batch_write_ms += (time.monotonic() - t_write_0) * 1000

                    # Collect valid changed file paths
                    valid_changes = []
                    for change in added_or_modified:
                        full_path = root / change.path
                        if full_path.exists():
                            valid_changes.append(change)

                    if not valid_changes:
                        # Skip parsing if no valid files
                        pass
                    else:
                        all_paths = [str(root / c.path) for c in valid_changes]
                        parallel_cfg = bsg_cfg.get("parallel", {}) or {}
                        if parallel_cfg.get("enabled", True):
                            max_workers = (
                                min(
                                    int(parallel_cfg.get("max_workers", 4)),
                                    len(all_paths),
                                )
                                if len(all_paths) > 1
                                else 1
                            )
                        else:
                            max_workers = 1

                        # Precompiled blob collection — preserves all entities (including
                        # duplicate-named ones that would collide in InMemoryGraph's dict).
                        # This mirrors the build flow's write_precompiled_callback.
                        precompiled_write_batch: list[dict] = []

                        def write_precompiled_callback(
                            file_rel: str, blob_data: dict
                        ) -> None:
                            item = {
                                "file_path": file_rel,
                                "content_hash": blob_data.get("content_hash", ""),
                                "agent_blob": blob_data.get("agent_blob", b""),
                                "storage_blob": blob_data.get("storage_blob", b""),
                                "rels_blob": blob_data.get("rels_blob", b""),
                                "_use_precompiled": True,
                            }
                            precompiled_write_batch.append(item)

                        # Small patches finish under the show-after delay — no bar.
                        ph_extract = (
                            progress_engine.open_phase(
                                "extract", total=len(valid_changes)
                            )
                            if len(valid_changes) >= 25
                            else None
                        )
                        try:
                            batch_graph = indexer.build_graph(
                                root=str(root),
                                file_list=all_paths,
                                max_workers=max_workers,
                                plugin_host=plugin_host,
                                max_file_size_kb=max_file_size_kb,
                                verbose=options.verbose,
                                index_id=run_uuid,
                                external_scope_manager=dep_scope_manager,
                                graph_backend="in-memory",
                                skip_orphan_pruning=True,
                                write_callback=write_precompiled_callback,
                                progress_callback=(
                                    ph_extract.update if ph_extract else None
                                ),
                            )
                            for _, rel in indexer.get_unindexed_files():
                                unindexed_paths.add(rel)
                            indexer.clear_unindexed_files()
                        except Exception as exc:
                            LOGGER.warning("patch_batch_parse_failed", error=str(exc))
                            batch_graph = None
                        if ph_extract is not None:
                            ph_extract.close()

                        if batch_graph is not None:
                            # Decode precompiled blobs (preserves all entities including
                            # duplicate-named ones that collide in InMemoryGraph.entities dict)
                            if precompiled_write_batch:
                                decoded_items = decode_precompiled_batch(
                                    precompiled_write_batch
                                )
                            else:
                                decoded_items = []
                            decoded_by_file = {
                                item["file_path"]: item for item in decoded_items
                            }
                            precompiled_write_batch.clear()

                            # Group ALL relationships by source entity's file (for fallback
                            # and for extracting synthesized/derived rels added post-extraction)
                            root_str = str(root)
                            all_rels_by_file: dict[str, list] = defaultdict(list)
                            synthesized_rels_by_file: dict[str, list[dict]] = (
                                defaultdict(list)
                            )
                            for rel in batch_graph.relationships:
                                src_ent = batch_graph.get_entity(rel.source_id)
                                if src_ent and src_ent.file:
                                    rel_file = src_ent.file
                                    if rel_file.startswith(root_str):
                                        rel_file = rel_file[len(root_str) + 1 :]
                                    rel_dict = rel.to_dict()
                                    all_rels_by_file[rel_file].append(rel_dict)
                                    meta = rel_dict.get("metadata") or {}
                                    if meta.get("synthesized") or meta.get("derived"):
                                        synthesized_rels_by_file[rel_file].append(
                                            rel_dict
                                        )

                            # Build BSGMap as fallback for files not in precompiled blobs
                            bsg_map_batch = BSGMap.build(batch_graph, str(root))

                            # Post-extraction rule completion pass ran inside
                            # build_graph pre-compact (post-compact Arrow is
                            # read-only — see build.py). Accumulate its telemetry.
                            _cp_result = (
                                getattr(indexer, "rule_completion_stats", None) or {}
                            )
                            for _rn, _cnt in (_cp_result.get("hits") or {}).items():
                                _cp_hits_total[_rn] = _cp_hits_total.get(_rn, 0) + _cnt
                            _cp_plugins.update(_cp_result.get("plugins") or {})

                            for change in valid_changes:
                                file_rel = change.path
                                decoded = decoded_by_file.get(file_rel)

                                t_prep_0 = time.monotonic()

                                if decoded:
                                    # Primary path: use precompiled blobs (preserves duplicates)
                                    agent_view_data = decoded["agent_view_data"]
                                    storage_delta_data = decoded["storage_delta_data"]
                                    relationships_data = decoded["relationships_data"]
                                    content_hash = (
                                        decoded.get("content_hash", "")
                                        or change.new_hash
                                        or compute_file_hash(root / file_rel)
                                        or ""
                                    )
                                    agent_entities = agent_view_data.get("entities", [])
                                    # The agent view intentionally omits
                                    # content_hash — the node diff needs it to
                                    # detect body-only edits, so backfill from the
                                    # storage view by entity id.
                                    _hash_by_id = {
                                        e.get("id"): e.get("content_hash")
                                        for e in storage_delta_data.get("entities", [])
                                        if e.get("id") and e.get("content_hash")
                                    }
                                    for _e in agent_entities:
                                        if not _e.get("content_hash"):
                                            _e["content_hash"] = _hash_by_id.get(
                                                _e.get("id"), ""
                                            )
                                    entities_list = agent_entities
                                else:
                                    # Fallback: file wasn't precompiled (e.g. extraction error)
                                    # Use graph entities — may lose duplicates but better than nothing
                                    file_entities = bsg_map_batch.by_file.get(file_rel)
                                    if not file_entities:
                                        file_entities = [
                                            e
                                            for e in batch_graph.entities.values()
                                            if getattr(e, "file", "")
                                            and e.file.endswith(file_rel)
                                        ]
                                    entities_list = [
                                        e.to_dict() if hasattr(e, "to_dict") else e
                                        for e in file_entities
                                    ]

                                    agent_entities = project_agent_entities(
                                        file_entities
                                    )
                                    delta_entities = project_storage_delta_entities(
                                        file_entities
                                    )

                                    agent_view_data = {"entities": agent_entities}
                                    storage_delta_data = {"entities": delta_entities}
                                    relationships_data = all_rels_by_file.get(
                                        file_rel, []
                                    )
                                    content_hash = (
                                        change.new_hash
                                        or compute_file_hash(root / file_rel)
                                        or ""
                                    )

                                # Append synthesized module entities (minted by
                                # _register_module_entities post-extraction) — the
                                # precompiled blob predates them. agent_entities is
                                # the same list object held by agent_view_data.
                                for _ent in batch_graph.entities.values():
                                    if not (getattr(_ent, "metadata", None) or {}).get(
                                        "synthesized"
                                    ):
                                        continue
                                    _fp = _ent.file
                                    _erel = (
                                        _fp[len(root_str) + 1 :]
                                        if _fp.startswith(root_str)
                                        else _fp
                                    )
                                    if _erel != file_rel:
                                        continue
                                    if not any(
                                        e.get("id") == _ent.id for e in agent_entities
                                    ):
                                        agent_entities.append(
                                            {
                                                "id": _ent.id,
                                                "name": _ent.name,
                                                "type": _ent.type.name,
                                                "start_line": _ent.start_line,
                                                "end_line": _ent.end_line,
                                                "signature": _ent.signature,
                                                "fqn": _ent.fqn,
                                                "is_exported": False,
                                                "content_hash": _ent.content_hash,
                                                # bsg.* rule stamps — writer projection
                                                # bounds what persists; a bare dict
                                                # silently dropped module-entity rule hits.
                                                "metadata": dict(_ent.metadata or {}),
                                            }
                                        )

                                rels_list = relationships_data

                                write_batch.append(
                                    {
                                        "file_path": file_rel,
                                        "content_hash": content_hash,
                                        "agent_view_data": agent_view_data,
                                        "storage_delta_data": storage_delta_data,
                                        "relationships_data": relationships_data,
                                    }
                                )
                                t_batch_prep_ms += (time.monotonic() - t_prep_0) * 1000
                                new_entity_count += len(entities_list)
                                new_rel_count += len(rels_list)

                                new_item = write_batch[-1]
                                current_batch_bytes += estimate_batch_size_bytes(
                                    new_item
                                )

                                # Flush batch using configurable dynamic size or byte threshold (default 15MB)
                                if flush_batch_with_rss_guard(
                                    _flush_write_batch,
                                    count=len(write_batch),
                                    current_bytes=current_batch_bytes,
                                    batch_size=cfg.get("persistence", {}).get(
                                        "batch_size", 500
                                    ),
                                    bytes_threshold=cfg.get("persistence", {}).get(
                                        "batch_bytes_threshold", 15_728_640
                                    ),
                                    rss_flush_threshold_mb=rss_flush_threshold_mb,
                                ):
                                    write_batch = []
                                    current_batch_bytes = 0

                                # Fetch base-run entities for this file and diff
                                if base_run_internal_id is not None:
                                    old_entities = (
                                        db.get_agent_entities_for_file(
                                            base_run_internal_id, file_rel
                                        )
                                        or []
                                    )
                                    from batho.modules.graph.diff_engine.node_diff import (
                                        diff_file_nodes,
                                    )

                                    node_diffs = diff_file_nodes(
                                        old_entities, agent_entities, file_rel
                                    )
                                    node_diffs = _filter_legacy_hash_diffs(
                                        old_entities,
                                        agent_entities,
                                        node_diffs,
                                        old_file_hash=getattr(change, "old_hash", None),
                                    )
                                    if node_diffs:
                                        db.record_file_changelog(
                                            run_internal_id,
                                            base_run_internal_id,
                                            node_diffs,
                                        )
                                        for diff in node_diffs:
                                            if diff.change_kind == "added":
                                                nodes_added += 1
                                            elif diff.change_kind == "removed":
                                                nodes_removed += 1
                                            elif diff.change_kind == "modified":
                                                nodes_modified += 1
                                            elif diff.change_kind == "renamed":
                                                nodes_renamed += 1

                    # Flush any remaining files in batch
                    ph_persist = progress_engine.open_phase("persist", unit="files")
                    if write_batch:
                        _flush_write_batch()

                    # Append synthesized/derived relationships that were added AFTER
                    # precompilation (stub resolution, hierarchy, overrides, semantic overlay).
                    # These are not in the precompiled rels_blob, so we append them separately.
                    if batch_graph is not None and synthesized_rels_by_file:
                        for file_rel, syn_rels in synthesized_rels_by_file.items():
                            if syn_rels:
                                db.append_relationships_for_file(
                                    run_internal_id,
                                    file_rel,
                                    syn_rels,
                                )

                    # Persist stub-resolution rewrites: the stored worker rels carry
                    # pre-resolution "unresolved:" targets; apply the resolved map at
                    # writer finalize so the merged view matches the resolved graph.
                    db.set_stub_resolutions(
                        run_internal_id,
                        getattr(indexer, "stub_resolutions", None) or {},
                        entity_meta=getattr(indexer, "stub_entity_meta", None),
                    )

            # --- Record removed entities BEFORE tracking rows are deleted ---
            # get_agent_entities_for_file resolves path → file_id via file_tracking;
            # once handle_deleted_files drops the row the lookup returns [] and the
            # removal is never recorded in file_changelog.
            for change in deleted:
                # Fetch base-run entities for this deleted file and record their removal
                if base_run_internal_id is not None:
                    old_entities = (
                        db.get_agent_entities_for_file(
                            base_run_internal_id, change.path
                        )
                        or []
                    )
                    if old_entities:
                        from batho.modules.graph.diff_engine.node_diff import (
                            diff_file_nodes,
                        )

                        node_diffs = diff_file_nodes(old_entities, [], change.path)
                        if node_diffs:
                            db.record_file_changelog(
                                run_internal_id, base_run_internal_id, node_diffs
                            )
                            for diff in node_diffs:
                                if diff.change_kind == "removed":
                                    nodes_removed += 1

            # --- Update file tracking ---
            deleted_paths = {change.path for change in deleted}
            incremental_engine.handle_deleted_files(deleted_paths)

            fingerprints = []
            for change in added_or_modified:
                full_path = root / change.path
                if full_path.exists():
                    try:
                        stat = full_path.stat()
                        content_hash = (
                            change.new_hash or compute_file_hash(full_path) or ""
                        )
                        is_indexed = 0 if change.path in unindexed_paths else 1
                        fingerprints.append(
                            {
                                "file_path": change.path,
                                "content_hash": content_hash,
                                "mtime": stat.st_mtime,
                                "mtime_ns": getattr(
                                    stat, "st_mtime_ns", int(stat.st_mtime * 1e9)
                                ),
                                "inode": getattr(stat, "st_ino", None),
                                "size": stat.st_size,
                                "is_indexed": is_indexed,
                                "last_run_id": run_uuid,
                                "encoding": "utf-8",
                            }
                        )
                    except OSError:
                        pass
            incremental_engine.update_state(fingerprints)

            # --- Compact Arrow store, then resolve dangling cross-file references ---
            try:
                store.compact()
            except Exception as exc:
                LOGGER.warning("failed_to_compact_bsg_store_patch", error=str(exc))

            try:
                resolved_joined = store.resolve_dangling(None)
                LOGGER.info("cross_file_relationships_resolved", count=resolved_joined)
            except Exception as exc:
                LOGGER.warning("cross_file_relationships_failed", error=str(exc))

            # Compact delta sidecar (writes bsg/<patch_uuid>/)
            try:
                delta_store.compact()
            except Exception as exc:
                LOGGER.warning("failed_to_compact_delta_store", error=str(exc))

            store.finalize()

            # --- Complete run ---
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            file_count = len(db.get_all_file_hashes())
            total_entities = store.entity_count
            total_rels = store.rel_count

            db.complete_run(
                run_uuid,
                entity_count=total_entities,
                rel_count=total_rels,
                file_count=file_count,
                duration_ms=elapsed_ms,
                is_patch=True,
                counts_from_views=True,
            )
            completed_run = db.get_run(run_uuid) or {}
            if isinstance(completed_run.get("entity_count"), int):
                total_entities = completed_run["entity_count"]
            if isinstance(completed_run.get("rel_count"), int):
                total_rels = completed_run["rel_count"]
            if isinstance(completed_run.get("file_count"), int):
                file_count = completed_run["file_count"]
            if ph_persist is not None:
                ph_persist.close()

            # --- Finalize Run Artifacts ---
            metrics = compute_run_metrics(store, db, root)

            telemetry = {
                "duration_ms": elapsed_ms,
                "batch_prep_ms": t_batch_prep_ms,
                "batch_write_ms": t_batch_write_ms,
                "files_indexed": file_count,
                "entity_count": metrics["context_overview"]["total_entities"],
                "rel_count": metrics["context_overview"]["total_relationships"],
                "git_commit": git_commit,
                "git_branch": git_branch,
                # T22/T23: plugin provenance + drift (spec §6.5). None when the
                # host carries no plugins (--no-plugins).
                "plugin_fingerprint": current_plugin_fingerprint,
                "plugin_fingerprint_drift": plugin_fingerprint_drift,
                "metadata_schema": "batho-meta.v2",
                "hook_telemetry": (
                    plugin_host.telemetry.snapshot()
                    if plugin_host is not None and plugin_host.plugin_ids
                    else None
                ),
            }

            total_base_files = len(db.get_all_file_tracking())
            files_changed = len(changes)
            churn_pct = (
                (files_changed / total_base_files * 100.0)
                if total_base_files > 0
                else 0.0
            )
            churn_pct = float(min(max(churn_pct, 0.0), 100.0))

            delta_stats = {
                "nodes_added": nodes_added,
                "nodes_removed": nodes_removed,
                "nodes_modified": nodes_modified,
                "nodes_renamed": nodes_renamed,
                "files_changed": files_changed,
                "files_added": sum(
                    1 for c in changes if c.change_type == FileChangeType.ADDED
                ),
                "files_deleted": sum(
                    1 for c in changes if c.change_type == FileChangeType.DELETED
                ),
                "churn_pct": churn_pct,
                "base_run_uuid": base_run_uuid or None,
            }

            store.cleanup_streams()
            delta_store.cleanup_streams()

            # --- Rebuild communities from updated graph ---
            # Runs BEFORE the enrich collect so the gap profile's community
            # stats reflect this run, not the previous one.
            community_cfg = cfg.get("community_detection", {})
            communities_stale = False
            if community_cfg.get("enabled", True):
                outcome = refresh_communities(
                    db,
                    lambda: load_communities_graph_from_artifact(db, root),
                    bundle_dir,
                    community_cfg,
                    run_uuid=run_uuid,
                    failed_event="community_detection_rebuild_failed",
                    stale_reason="community_detection_rebuild_failed",
                )
                if outcome.applied:
                    LOGGER.info(
                        "community_detection_rebuilt",
                        communities=outcome.communities,
                        duration_ms=round(outcome.duration_ms, 2),
                    )
                communities_stale = outcome.stale
            else:
                # Detection disabled: clear rows from an earlier
                # detection-enabled run so downstream observes the true
                # zero-community state.
                clear_communities_ipc(bundle_dir, db, run_uuid)

            artifact_blobs_cfg = cfg.get("artifact_blobs", {})

            # T05: rule-stats.v1 payload — per-rule telemetry for longitudinal
            # fitness scoring; null when rules disabled.
            _rules_section = (getattr(indexer, "build_stats", {}) or {}).get(
                "rules"
            ) or {}
            _rule_stats_payload = _rules_section.get("rule_stats_payload")
            if _rule_stats_payload:
                _rule_stats_payload = {**_rule_stats_payload, "run_kind": "patch"}
                _rule_stats_payload = merge_completion_hits(
                    _rule_stats_payload, _cp_hits_total, _cp_plugins
                )

            # Security audit: reuse the interception stats merged during worker
            # extraction (same source build uses); empty skeleton when rules are
            # disabled so the column shape stays stable. run_kind/scope mark the
            # payload as delta-scoped so consumers can distinguish a whole-repo
            # audit (build) from a changed-files audit (patch).
            _security_audit = {
                **(
                    _rules_section.get("security_audit")
                    or {"schema_version": "interception-stats.v1", "plugins": {}}
                ),
                "run_kind": "patch",
                "scope": "delta",
            }

            # enrich_profile + enrich_score — refreshed each patch so reports
            # and scoring reflect the latest graph (best-effort).
            finalize_run_enrich(
                db,
                run_internal_id,
                run_uuid,
                root,
                artifacts={
                    "context_overview": metrics["context_overview"],
                    "telemetry_metrics": telemetry,
                    "structural_metrics": metrics["structural_metrics"],
                    "security_audit": _security_audit,
                    "artifact_payload": metrics["artifact_payload"],
                    "delta_stats": delta_stats,
                    "rule_stats": _rule_stats_payload,
                },
                rule_stats_payload=_rule_stats_payload,
                entity_count=total_entities,
                communities_stale=communities_stale,
                plugin_host=plugin_host,
                telemetry=telemetry,
                blob_config=artifact_blobs_cfg,
            )
            LOGGER.info(
                "patch_complete",
                run_id=run_uuid,
                files=file_count,
                changes=len(changes),
                duration_ms=elapsed_ms,
            )

            # Prune file changelog
            file_changelog_max_runs = cfg.get("indexer", {}).get(
                "file_changelog_max_runs", 100
            )
            db.prune_file_changelog(max_runs=file_changelog_max_runs)

            warnings_list = list(getattr(indexer, "warnings", [])) if indexer else []
            if plugin_fingerprint_drift:
                warnings_list.append(drift_msg)
            return PatchResult(
                success=True,
                run_id=run_uuid,
                base_snapshot_id=base_run_uuid,
                new_snapshot_id="",
                changes_applied=len(changes),
                added=sum(1 for c in changes if c.change_type == FileChangeType.ADDED),
                modified=sum(
                    1 for c in changes if c.change_type == FileChangeType.MODIFIED
                ),
                deleted=sum(
                    1 for c in changes if c.change_type == FileChangeType.DELETED
                ),
                entity_count=total_entities,
                relationship_count=total_rels,
                duration_ms=elapsed_ms,
                nodes_added=nodes_added,
                nodes_removed=nodes_removed,
                nodes_modified=nodes_modified,
                nodes_renamed=nodes_renamed,
                warnings=warnings_list,
            )

    except Exception as e:
        # Mark run as failed on any unhandled exception
        LOGGER.error("patch_unhandled_exception", error=str(e))
        if progress_engine is not None:
            progress_engine.abort()
        cleanup_run_resources(
            store=store,
            delta_store=delta_store,
            store_event="patch_store_cleanup_failed",
            delta_store_event="patch_delta_store_cleanup_failed",
        )
        mark_run_failed(db, run_uuid, e, event="patch_fail_run_error")
        return PatchResult(
            success=False,
            run_id=run_uuid,
            base_snapshot_id=base_run_uuid,
            warnings=[f"Unhandled exception: {e}"],
        )
