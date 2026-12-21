"""batho/modules/graph/builder/build_phases.py — build_graph preparation, discovery, extraction, materialization.

Behavior-preserving phase extraction from the former 1,105-line
``CodeGraphIndexer.build_graph`` (ARCH-GRAPH-019). Each phase owns one
concern and exchanges explicit ``BuildRequest`` / ``BuildSettings`` /
``MaterializationResult`` values. Process dependencies that tests patch on
the codegraph module are injected via ``BuildRuntime``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import batho.utils.memory_monitor
from batho.core.schemas import (
    Entity,
    EntityType,
    Relationship,
    detect_package_from_config,
)
from batho.modules.extraction.scope_manager import ScopeManager
from batho.utils.ignore import is_ignored, load_ignore_spec
from batho.utils.memory_monitor import cap_workers_by_ram

from batho.modules.graph.builder.build_context import (
    BuildRequest,
    BuildRuntime,
    BuildSettings,
    MaterializationResult,
)
from batho.modules.graph.builder.resolution.common import (
    merge_external_scope,
    relative_path_key,
)
from batho.modules.graph.builder.resolution.context import ResolutionContext

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend

def _log_file_error(
    logger: Any, filepath: str, error: Exception, error_type: str = "parse"
) -> None:
    """Centralized error handling for file processing failures."""
    error_context = {
        "filepath": filepath,
        "error": str(error),
        "error_type": error_type,
    }
    if error_type == "parse":
        logger.warning("file_parse_failed", **error_context)
    elif error_type == "graph_update":
        logger.error("graph_update_failed", **error_context)
    elif error_type == "future_processing":
        logger.error("future_processing_failed", **error_context)
    else:
        logger.error("file_processing_failed", **error_context)


def _worker_result_was_cached(local_hits: dict[str, Any]) -> bool:
    """Whether a worker result was served from the AST cache.

    The extraction worker emits ``rule_perf`` only on the parse path; a
    cache-hit result carries ``rules_loaded``/``rule_hits`` without it.
    An explicit ``cached`` key, if a worker supplies one, wins.
    """
    if "cached" in local_hits:
        return bool(local_hits["cached"])
    return "rule_perf" not in local_hits


class BuildPhasesMixin:
    """Preparation, candidate discovery, extraction, and materialization phases."""

    logger: Any
    _root: Path | None
    _cache: Any
    _resolution_ctx: ResolutionContext
    _keep_nodes: set[str]
    _unindexed_files: list[tuple[str, str]]
    _indexed_files: list[str]
    _precompiled_hashes: dict[str, str]
    rule_completion_stats: dict[str, Any]
    warnings: list[str]
    _stub_file_norm: dict[str, str]
    _bsg_rules_loaded: list | None
    _bsg_rules_fingerprint: str
    _bsg_rules_stats: dict[str, Any]
    _bsg_fail_on_rule_error: bool
    _plugin_host: Any
    _plugin_cache_fingerprint: str
    build_stats: dict[str, Any]

    def _reset_build_state(self) -> None:
        """Clear every per-build channel before a new build starts.

        Rewrite channels (``stub_resolutions`` / ``stub_entity_meta``) still
        accumulate across resolution passes *within* one build, but never
        leak from a previous build on a reused indexer (ARCH-GRAPH-005).
        """
        self._resolution_ctx = ResolutionContext()
        self._keep_nodes = set()
        self._unindexed_files = []
        self._indexed_files = []
        self._precompiled_hashes = {}
        self.rule_completion_stats = {"evaluated": 0, "hits": {}, "plugins": {}}
        self.warnings = []
        self._stub_file_norm = {}
        self._bsg_rules_loaded = None
        self._bsg_rules_fingerprint = ""
        self._bsg_rules_stats = {}
        self._bsg_fail_on_rule_error = False
        self._plugin_host = None
        self._plugin_cache_fingerprint = ""
        self._graph = None

    def _build_prepare(
        self,
        runtime: BuildRuntime,
        request: BuildRequest,
    ) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        """Validate the request, bind plugin host, and load config."""
        root = request.root
        if not root or not isinstance(root, str):
            raise ValueError("root must be a non-empty string")

        root_path = Path(root).resolve()
        if not root_path.exists():
            raise OSError(f"Root directory does not exist: {root_path}")

        # T22: PluginHost carried through extraction (dispatch wired in T11).
        # An empty host (no registered plugins — the --no-plugins host) is
        # normalized to None so engine call sites take their compiled-in
        # fallbacks instead of dispatching against empty pack data. The
        # runtime binding is refreshed every build_graph so a previous run's
        # host cannot leak into this one in a long-lived process.
        self._plugin_host = (
            request.plugin_host
            if request.plugin_host is not None
            and getattr(request.plugin_host, "plugin_ids", None)
            else None
        )
        try:
            from batho_plugin.runtime import set_active_plugin_host

            set_active_plugin_host(self._plugin_host)
        except Exception as exc:
            self.logger.warning("plugin_host_bind_failed", error=str(exc))

        # T15: cache-variant plugin component, computed once per build_graph
        # (host is fixed for the run; gated by plugins.fingerprint_in_cache).
        self._plugin_cache_fingerprint = ""
        if self._plugin_host is not None:
            try:
                plugins_cfg = runtime.get_config(root_path).get("plugins", {}) or {}
                if plugins_cfg.get("fingerprint_in_cache", True):
                    from batho_plugin.fingerprint import fingerprint_from_host

                    self._plugin_cache_fingerprint = fingerprint_from_host(
                        self._plugin_host
                    )
            except Exception as exc:
                self.logger.warning("plugin_fingerprint_failed", error=str(exc))

        if not root_path.is_dir():
            raise OSError(f"Root path is not a directory: {root_path}")

        # Fresh package-root/manifest evidence per pass, BEFORE extraction
        # consumes it: the module-level caches in package_roots are keyed
        # process-wide, so a previous build_graph/set_active_root for a
        # different root would otherwise leak stale roots into this run.
        runtime.reset_package_roots()

        if request.max_file_size_kb is not None and (
            not isinstance(request.max_file_size_kb, (int, float))
            or request.max_file_size_kb <= 0
        ):
            raise ValueError("max_file_size_kb must be a positive number or None")
        if request.max_workers < 0:
            raise ValueError("max_workers must be non-negative")
        if request.extensions is not None:
            if not isinstance(request.extensions, list) or not all(
                isinstance(ext, str) for ext in request.extensions
            ):
                raise ValueError("extensions must be a list of strings or None")

        cfg = runtime.get_config(root_path)
        memory_cfg = cfg.get("memory", {})
        return root_path, cfg, memory_cfg

    def _build_settings(
        self,
        runtime: BuildRuntime,
        root_path: Path,
        cfg: dict[str, Any],
        memory_cfg: dict[str, Any],
        request: BuildRequest,
    ) -> BuildSettings:
        """Resolve config-driven limits, parsing config, and ignore spec."""
        from batho.modules.extraction.submodules.parser_factory.registry import (
            set_parsing_config,
        )

        configured_max_file_size_kb = (
            request.max_file_size_kb
            if request.max_file_size_kb is not None
            else cfg["indexer"]["max_file_size_kb"]
        )
        configured_max_workers = (
            request.max_workers
            if request.max_workers > 0
            else cfg["indexer"].get("max_workers", 0)
        )
        max_indexed_files_cap: int | None = cfg["indexer"].get("max_indexed_files")
        fail_on_warning = cfg["indexer"].get("fail_on_warning", False)
        strict_mode = cfg["indexer"].get("strict", False)
        ext_set: frozenset[str] | None = (
            frozenset(e if e.startswith(".") else f".{e}" for e in request.extensions)
            if request.extensions is not None
            else None
        )

        # Load BSG configuration for ignore settings
        bsg_cfg = cfg.get("bsg", {})
        if request.ast_cache_enabled is not None:
            bsg_cfg = dict(bsg_cfg)
            cache_cfg = dict(bsg_cfg.get("cache", {}))
            cache_cfg["enabled"] = bool(request.ast_cache_enabled)
            bsg_cfg["cache"] = cache_cfg
        bsg_cache_cfg = bsg_cfg.get("cache", {})
        bidirectional_cfg = bsg_cfg.get("bidirectional", {})
        include_gaps_cfg = bool(bidirectional_cfg.get("include_gaps", False))
        include_gaps_flag = (
            include_gaps_cfg
            if request.include_gaps is None
            else bool(request.include_gaps)
        )
        bsg_parsing_cfg = self._effective_parsing_config()
        set_parsing_config(bsg_parsing_cfg)
        # Also update bsg_cfg so the parsing config flows to worker processes
        # via extract_and_emit_parallel(bsg_cfg=...).
        if bsg_cfg.get("parsing") is not None or bsg_parsing_cfg:
            bsg_cfg = dict(bsg_cfg)
            bsg_cfg["parsing"] = bsg_parsing_cfg

        bsg_symbol_cfg = bsg_cfg.get("symbol_resolution", {})
        symbol_resolution_enabled = bsg_symbol_cfg.get("enabled", True)

        ignore_spec = load_ignore_spec(
            root_path,
            extra_patterns=cfg["indexer"].get("ignore_patterns"),
            ignore_files=cfg["indexer"].get("ignore_files"),
            default_patterns_file=cfg["indexer"].get("default_patterns_file"),
            use_defaults=cfg["indexer"].get("ignore_defaults", True),
        )

        return BuildSettings(
            request=request,
            root_path=root_path,
            cfg=cfg,
            memory_cfg=memory_cfg,
            configured_max_file_size_kb=configured_max_file_size_kb,
            configured_max_workers=configured_max_workers,
            max_indexed_files_cap=max_indexed_files_cap,
            fail_on_warning=fail_on_warning,
            strict_mode=strict_mode,
            ext_set=ext_set,
            bsg_cfg=bsg_cfg,
            bsg_cache_cfg=bsg_cache_cfg,
            include_gaps_flag=include_gaps_flag,
            symbol_resolution_enabled=symbol_resolution_enabled,
            ignore_spec=ignore_spec,
            max_per_worker_mb=float(memory_cfg.get("max_per_worker_mb", 150.0)),
            rss_flush_threshold_mb=float(
                memory_cfg.get("rss_flush_threshold_mb", 1000.0)
            ),
        )

    def _build_collect_candidates(
        self, runtime: BuildRuntime, settings: BuildSettings
    ) -> list[tuple[Path, str]]:
        """Discover candidate files (explicit file_list or full-tree walk)."""
        from batho.modules.extraction.submodules.parser_factory.registry import (
            get_extractor as _registry_get_extractor,
        )

        request = settings.request
        root_path = settings.root_path
        cfg = settings.cfg
        extractor = request.extractor
        ext_set = settings.ext_set
        ignore_spec = settings.ignore_spec

        candidates: list[tuple[Path, str]] = []
        skipped_paths: list[Path] = []

        if request.file_list is not None:
            # Use specific file list (incremental patch mode). An explicit
            # empty list is an empty input — never a full-tree walk.
            for file_path_str in request.file_list:
                file_path = Path(file_path_str).resolve()
                if not file_path.is_file():
                    continue
                try:
                    rel_path = file_path.relative_to(root_path).as_posix()
                except ValueError:
                    rel_path = str(file_path)
                if ignore_spec and ignore_spec.match_file(rel_path):
                    continue

                suffix = file_path.suffix.lower()
                if extractor is not None:
                    if ext_set is not None and suffix not in ext_set:
                        continue
                    candidates.append((file_path, str(file_path)))
                else:
                    file_extractor = _registry_get_extractor(suffix)
                    if file_extractor is None:
                        self._unindexed_files.append((str(file_path), rel_path))
                        continue
                    if ext_set is not None and suffix not in ext_set:
                        continue
                    candidates.append((file_path, str(file_path)))
        else:
            # Walk directory tree (full build mode).
            # T3: build-report visibility — collect every path the ignore
            # spec filters out so the build can report skip breakdown.
            for dirpath, dirnames, filenames in runtime.walk_ignored(
                root_path, spec=ignore_spec, skipped_paths=skipped_paths
            ):
                for filename in filenames:
                    file_path = dirpath / filename
                    if not file_path.is_file():
                        continue

                    suffix = file_path.suffix.lower()
                    if extractor is not None:
                        if ext_set is not None and suffix not in ext_set:
                            continue
                        candidates.append((file_path, str(file_path)))
                    else:
                        file_extractor = _registry_get_extractor(suffix)
                        if file_extractor is None:
                            try:
                                rel = file_path.relative_to(root_path).as_posix()
                            except ValueError:
                                rel = str(file_path)
                            self._unindexed_files.append((str(file_path), rel))
                            continue
                        if ext_set is not None and suffix not in ext_set:
                            continue
                        candidates.append((file_path, str(file_path)))

        candidates.sort(
            key=lambda item: (
                relative_path_key(item[0], item[1], root_path),
                item[1],
            )
        )
        if settings.max_indexed_files_cap:
            candidates = candidates[: settings.max_indexed_files_cap]
        self._unindexed_files.sort(key=lambda item: (item[1], item[0]))

        # T3: hygiene visibility — report how many paths the built-in
        # default patterns vs user/gitignore patterns filtered out.
        if request.file_list is None and skipped_paths:
            if cfg["indexer"].get("ignore_defaults", True):
                user_only_spec = load_ignore_spec(
                    root_path,
                    extra_patterns=cfg["indexer"].get("ignore_patterns"),
                    ignore_files=cfg["indexer"].get("ignore_files"),
                    use_defaults=False,
                )
                skipped_by_user = sum(
                    1 for p in skipped_paths if is_ignored(p, root_path, user_only_spec)
                )
            else:
                skipped_by_user = sum(
                    1 for p in skipped_paths if is_ignored(p, root_path, ignore_spec)
                )
            self.logger.info(
                "ignore_skip_breakdown",
                skipped_by_default_patterns=len(skipped_paths) - skipped_by_user,
                skipped_by_user_patterns=skipped_by_user,
                total_skipped=len(skipped_paths),
            )

        # Check for case-insensitive collisions if on a case-insensitive filesystem
        from batho.utils.path_sanitizer import is_filesystem_case_insensitive

        if is_filesystem_case_insensitive(root_path):
            seen_lower: dict[str, str] = {}
            for file_path, rel in candidates:
                rel_lower = rel.lower()
                if rel_lower in seen_lower:
                    msg = (
                        f"Case-insensitive path collision detected: '{rel}' "
                        f"collides with '{seen_lower[rel_lower]}'."
                    )
                    self.logger.warning("path_case_collision", warning=msg)
                    self.warnings.append(msg)
                else:
                    seen_lower[rel_lower] = rel

        if request.progress_discovered_callback is not None:
            try:
                request.progress_discovered_callback(len(candidates))
            except Exception as exc:
                self.logger.debug(
                    "progress_discovered_callback_failed", error=str(exc)
                )

        if request.verbose:
            self.logger.info(
                "index_candidates_discovered",
                candidates=len(candidates),
            )
        return candidates

    def _build_worker_count(
        self, settings: BuildSettings, file_count: int
    ) -> int:
        """Select extraction worker count, capped by available RAM."""
        if settings.configured_max_workers > 0:
            actual_workers = settings.configured_max_workers
        else:
            cpu_count = os.cpu_count() or 4
            worker_cap = min(32, cpu_count * 2)
            if file_count <= 50:
                actual_workers = min(4, worker_cap)
            elif file_count <= 200:
                actual_workers = min(8, worker_cap)
            elif file_count <= 1000:
                actual_workers = min(16, worker_cap)
            else:
                actual_workers = worker_cap
            actual_workers = min(actual_workers, max(1, file_count))

        actual_workers = cap_workers_by_ram(
            actual_workers, settings.max_per_worker_mb
        )
        self.logger.info(
            "indexer_workers_selected",
            workers=actual_workers,
            configured_max=settings.configured_max_workers,
            max_per_worker_mb=settings.max_per_worker_mb,
        )
        return actual_workers

    def _build_maybe_force_gc(self, monitor: Any, rss_flush_threshold_mb: float) -> None:
        """Force a GC pass when monitor RSS exceeds the configured threshold."""
        if monitor and hasattr(monitor, "get_memory_stats"):
            final_stats = monitor.get_memory_stats()
            if final_stats.rss_mb > rss_flush_threshold_mb:
                gc_result = batho.utils.memory_monitor.force_garbage_collection()
                self.logger.info(
                    "memory_cleanup_performed",
                    memory_before_mb=f"{final_stats.rss_mb:.1f}",
                    objects_freed=gc_result.get("objects_freed", 0),
                )

    def _build_create_backend(
        self, settings: BuildSettings, candidate_count: int
    ) -> tuple[Any, str, Path | None]:
        """Resolve the backend policy, validate staging, and construct the graph."""
        from batho.core.config.models import GraphBackendConfig
        from batho.modules.graph.builder.factory import (
            AVG_ENTITIES_PER_FILE,
            create_graph,
            resolve_graph_backend,
        )

        root_path = settings.root_path
        backend_cfg = settings.cfg.get("graph", {}).get("backend", {})
        gbd = GraphBackendConfig()
        configured_backend = settings.request.graph_backend or backend_cfg.get(
            "backend", gbd.backend
        )
        estimated_entities = candidate_count * AVG_ENTITIES_PER_FILE
        resolved_backend = resolve_graph_backend(
            configured_backend,
            candidate_count,
            estimated_entities,
            backend_cfg.get("auto_threshold_files", gbd.auto_threshold_files),
            backend_cfg.get("auto_threshold_entities", gbd.auto_threshold_entities),
        )
        self.logger.info(
            "graph_backend_selected",
            backend=resolved_backend,
            candidates=candidate_count,
            estimated_entities=estimated_entities,
            configured=configured_backend,
        )

        staging_dir: Path | None = None
        if resolved_backend == "arrow":
            # Containment: arrow_staging_dir comes from the indexed repo's
            # config/env — it must stay under <root>/.batho (absolute paths
            # and ".." escapes are rejected) because close() removes staging
            # artifacts at the end of the build.
            from batho.utils.path_sanitizer import PathSecurityError

            staging_cfg = backend_cfg.get(
                "arrow_staging_dir", gbd.arrow_staging_dir
            )
            staging_dir = (root_path / staging_cfg).resolve()
            batho_root = (root_path / ".batho").resolve()
            if staging_dir != batho_root and batho_root not in staging_dir.parents:
                raise PathSecurityError(
                    f"graph.backend.arrow_staging_dir escapes {batho_root}: {staging_cfg!r}"
                )
            # Preflight: fall back to in-memory when the staging area is not
            # writable (read-only mounts) instead of failing the build.
            try:
                staging_dir.mkdir(parents=True, exist_ok=True)
                probe = staging_dir / ".write_probe"
                probe.write_bytes(b"")
                probe.unlink()
            except OSError as exc:
                self.logger.warning(
                    "graph_backend_arrow_unwritable_fallback",
                    staging_dir=str(staging_dir),
                    error=str(exc),
                )
                resolved_backend = "in-memory"
                staging_dir = None

        graph = create_graph(
            resolved_backend,
            staging_dir=staging_dir,
            arrow_config=backend_cfg,
        )
        return graph, resolved_backend, staging_dir

    def _build_extract(
        self,
        runtime: BuildRuntime,
        settings: BuildSettings,
        candidates: list[tuple[Path, str]],
    ) -> tuple[list[tuple], int, dict[str, Any]]:
        """Run parallel extraction and register unindexed/failed candidates."""
        request = settings.request
        root_path = settings.root_path

        package_obj = detect_package_from_config(root_path)
        package_dict = package_obj.to_dict() if package_obj else None

        # T3: per-file identity — map every manifest dir to its package
        # metadata so each file is stamped with its governing package.
        package_map: dict[str, list[dict]] | None = None
        try:
            from batho.modules.dependency.manifest_parser import ManifestParser

            ws_packages = ManifestParser.detect_workspace_packages(root_path)
            if ws_packages:
                package_map = {
                    rel_dir: [m.to_dict() for m in ws_packages[rel_dir]]
                    for rel_dir in sorted(ws_packages)
                }
        except Exception as map_error:
            self.logger.warning(
                "workspace_package_map_failed", error=str(map_error)
            )
            package_map = None

        # Store precompiled content hashes for async persistence/file tracking.
        # Heavy blobs are streamed to persistence via write_callback instead.
        self._precompiled_hashes = {}

        def on_result_extracted(res: tuple) -> None:
            if res is None:
                return
            filepath = res[0]
            content_hash = res[1]
            rel_bytes = res[3]
            agent_blob = res[4]
            storage_blob = res[5]

            self._precompiled_hashes[filepath] = content_hash

            if request.write_callback is not None:
                try:
                    file_rel = Path(filepath).relative_to(root_path).as_posix()
                except ValueError:
                    file_rel = filepath
                blob_data = {
                    "content_hash": content_hash,
                    "agent_blob": agent_blob,
                    "storage_blob": storage_blob,
                    "rels_blob": rel_bytes,
                }
                request.write_callback(file_rel, blob_data)

        self.logger.info(
            "single_pass_extraction_started", candidates=len(candidates)
        )
        bsg_cfg_payload = dict(settings.bsg_cfg)
        bsg_cfg_payload["root_path"] = str(root_path)
        # Effective rules config incl. plugins.overrides -> plugins_overrides
        # so the worker rules load and rules_fingerprint match the serial
        # _bsg_rules path.
        from batho_plugin.rule_engine import effective_rules_config

        bsg_cfg_payload["rules"] = effective_rules_config(settings.cfg)

        # Ensure cache path is present so workers can initialize BathoCache
        _cache_cfg = dict(bsg_cfg_payload.get("cache", {}))
        if not _cache_cfg.get("path") and self._cache._db is not None:
            _cache_cfg["path"] = str(self._cache._db.repo_root)
            bsg_cfg_payload["cache"] = _cache_cfg

        ast_cache_dir_str = (
            str(self._cache._ast_cache.cache_dir)
            if self._cache._ast_cache is not None
            else None
        )
        # Load effective rules once here and share them with the extraction
        # pipeline (workers included) — both paths need the same ruleset +
        # fingerprint, and re-running plugin discovery in the pipeline doubled
        # patch/build rule-load cost.
        preloaded_bsg_rules = self._bsg_rules()
        results, extract_errors, merged_audit = runtime.extract(
            candidates,
            settings.configured_max_file_size_kb,
            bsg_cfg_payload,
            package_dict=package_dict,
            package_map=package_map,
            index_id=request.index_id,
            include_gaps=settings.include_gaps_flag,
            plugin_host=request.plugin_host,
            result_callback=on_result_extracted,
            ast_cache_dir=ast_cache_dir_str,
            progress_callback=request.progress_callback,
            preloaded_rules=preloaded_bsg_rules,
            preloaded_rules_fingerprint=self._bsg_rules_fingerprint,
        )
        results.sort(
            key=lambda result: (
                relative_path_key(Path(result[0]), result[0], root_path),
                result[0],
            )
        )

        # Add failed or skipped candidates to unindexed files so they are
        # tracked as opaque snapshots.
        successful_paths = {r[0] for r in results}
        for file_path, filepath in candidates:
            if filepath not in successful_paths:
                try:
                    rel = file_path.relative_to(root_path).as_posix()
                except ValueError:
                    rel = str(filepath)
                if (str(file_path), rel) not in self._unindexed_files:
                    self._unindexed_files.append((str(file_path), rel))
        self._unindexed_files.sort(key=lambda item: (item[1], item[0]))
        return results, extract_errors, merged_audit

    def _build_scope_manager(
        self,
        results: list[tuple],
        external_scope_manager: Any,
        root_path: Path,
    ) -> ScopeManager:
        """Populate the ScopeManager from worker global manifests."""
        scope_manager = ScopeManager(root=root_path)
        scope_entries: list[tuple[str, str, str, str]] = []
        for result in results:
            # 8-tuple: (filepath, content_hash, hollow_bytes, rel_bytes,
            # agent_blob, storage_blob, global_manifest, local_hits)
            (
                filepath,
                _content_hash,
                _hollow_bytes,
                _rel_bytes,
                _agent_blob,
                _storage_blob,
                global_manifest,
                _local_hits,
            ) = result
            for entry in global_manifest:
                scope_entries.append(
                    (entry["name"], entry["id"], entry["type"], filepath)
                )
        scope_manager.define_global_symbols_qualified_bulk(scope_entries)

        if external_scope_manager is not None:
            merge_external_scope(scope_manager, external_scope_manager)
        return scope_manager

    def _build_materialize(
        self,
        graph: "GraphBackend",
        results: list[tuple],
        settings: BuildSettings,
    ) -> MaterializationResult:
        """Materialize hollow topology blobs into the graph backend."""
        import msgpack
        import zstandard as zstd

        zstd_decompressor = zstd.ZstdDecompressor()
        mat = MaterializationResult(
            indexed_files=[result[0] for result in results]
        )
        # Set now (not at the end of build_graph): _register_module_entities
        # runs mid-build and needs every indexed file, including files that
        # produced zero entities (e.g. empty-marker __init__.py).
        self._indexed_files = mat.indexed_files

        for i in range(len(results)):
            result = results[i]
            results[i] = None  # free heavy blobs as soon as consumed
            try:
                (
                    filepath,
                    _content_hash,
                    hollow_bytes,
                    rel_bytes,
                    _agent_blob,
                    _storage_blob,
                    _global_manifest,
                    local_hits,
                ) = result
                mat.total_rules_applied += local_hits.get("rules_applied", 0)
                mat.total_entities_tagged += local_hits.get("entities_tagged", 0)
                if not mat.total_rules_loaded:
                    mat.total_rules_loaded = local_hits.get("rules_loaded", 0)
                for _rn, _pr in (local_hits.get("rule_perf") or {}).items():
                    _acc = mat.total_rule_perf.setdefault(
                        _rn, {"match_calls": 0, "total_ns": 0}
                    )
                    _acc["match_calls"] += int(_pr.get("match_calls") or 0)
                    _acc["total_ns"] += int(_pr.get("total_ns") or 0)
                for _rn, _hits in (local_hits.get("rule_hits") or {}).items():
                    if _hits:
                        mat.total_rule_hits[_rn] = (
                            mat.total_rule_hits.get(_rn, 0) + int(_hits)
                        )
                        mat.total_rule_files[_rn] = (
                            mat.total_rule_files.get(_rn, 0) + 1
                        )
                if _worker_result_was_cached(local_hits):
                    mat.files_cached += 1

                # Deserialize hollow topology (lightweight - not compressed)
                hollow_topology = msgpack.unpackb(hollow_bytes)

                # Add hollow entities using model_construct (bypasses validation)
                for node in hollow_topology:
                    node_type = node["type"]
                    if isinstance(node_type, int):
                        node_type = EntityType(node_type)

                    metadata = {"is_hollow": True}
                    if "caller_scope" in node:
                        metadata["caller_scope"] = node["caller_scope"]
                    if "target_name" in node:
                        metadata["target_name"] = node["target_name"]
                    if "receiver_var" in node:
                        metadata["receiver_var"] = node["receiver_var"]
                    if "receiver_aliases" in node:
                        metadata["receiver_aliases"] = node["receiver_aliases"]
                    for _hier_key in ("bases", "extends", "implements"):
                        if _hier_key in node:
                            metadata[_hier_key] = node[_hier_key]
                    if node.get("is_exported"):
                        metadata["is_exported"] = True

                    ent = Entity.model_construct(
                        id_override=node["id"],
                        name=node["name"],
                        type=node_type,
                        file=node["file"],
                        start_line=node.get("start_line", 1),
                        end_line=node.get("end_line", 1),
                        start_byte=node.get("start_byte", 0),
                        end_byte=node.get("end_byte", 0),
                        parent_id=node.get("parent_id"),
                        raw_content=None,
                        raw_bytes=None,
                        signature=node.get("signature"),
                        metadata=metadata,
                    )
                    graph.add_entity(ent)

                # Deserialize relationships
                raw_rels = msgpack.unpackb(zstd_decompressor.decompress(rel_bytes))
                relationships = [Relationship.from_dict(d) for d in raw_rels]
                graph.add_relationships_batch(relationships)

                mat.files_parsed += 1
            except Exception as mat_error:
                _log_file_error(
                    self.logger, filepath, mat_error, "graph_materialize"
                )
                mat.errors += 1
                mat.files_skipped += 1

        results.clear()  # release any remaining extraction buffers
        return mat
