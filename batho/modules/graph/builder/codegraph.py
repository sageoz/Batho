"""batho/modules/graph/builder/codegraph.py — production code graph indexer facade.

Owns ``CodeGraphIndexer`` orchestration: single-file indexing entry points,
project-symbol registration, and the thin ``build_graph`` phase pipeline.
Storage, resolution, derivation, and build-phase implementations live in
cohesive sibling modules and are composed as mixins; public and
test-pinned private names remain re-exported here.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from batho.core.config import get_active_root
from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.extractor import ASTExtractor
from batho.modules.extraction.package_roots import (
    derived_module_variants,
)
from batho.modules.extraction.package_roots import (
    reset_caches as reset_package_root_caches,
)
from batho.modules.extraction.pipeline import extract_and_emit_parallel
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder import reexports
from batho.modules.graph.builder.build_context import (
    BuildRequest,
    BuildRuntime,
    resolve_runtime_config,
)
from batho.modules.graph.builder.build_finalize import BuildFinalizeMixin
from batho.modules.graph.builder.build_phases import BuildPhasesMixin
from batho.modules.graph.builder.indexing import IndexingMixin
from batho.modules.graph.builder.memory_graph import InMemoryGraph
from batho.modules.graph.builder.postprocess import PostProcessMixin
from batho.modules.graph.builder.resolution.batch import BatchResolutionMixin
from batho.modules.graph.builder.resolution.candidates import (
    StubCandidateResolutionMixin,
)
from batho.modules.graph.builder.resolution.common import (
    BOUNDED_REL_TYPES,
    CALLABLE_MEMBER_TYPES,
    DOC_LINK_MAX_BYTES,
    DOC_LINK_MAX_TARGETS,
    MEMBER_NAME_SUFFIX_RE_TEMPLATE,
    MRO_MAX_DEPTH,
    PRUNABLE_METHOD_NAMES,
    PY_IDENTIFIER_RE,
    PY_RELATIVE_IMPORT_RE,
    RELATIVE_MEMBER_TYPES,
    RESOLUTION_CONFIDENCE,
    STDLIB_MODULE_PREFIXES,
    TYPE_CONTAINER_NAMES,
    TYPE_IDENT_RE,
    TYPE_LIKE_ENTITY_TYPES,
    TYPE_NON_TYPE_NAMES,
    TYPE_WRAPPER_NAMES,
    external_qualified_name,
    member_name_matches,
    merge_external_scope,
    pick_type_ident,
    relative_path_key,
    return_type_name,
    signature_param_map,
    single_call_arg_ident,
)
from batho.modules.graph.builder.resolution.context import ResolutionContext
from batho.modules.graph.builder.resolution.external import (
    ensure_external_endpoint,
    materialize_external_symbols,
    register_synthesized_external,
)
from batho.modules.graph.builder.resolution.indexes import ResolutionIndexesMixin
from batho.modules.graph.builder.resolution.receiver import ReceiverResolutionMixin
from batho.modules.graph.builder.resolution.relative import (
    PythonRelativeResolutionMixin,
)
from batho.modules.graph.builder.updater import IncrementalGraphUpdater
from batho.modules.storage.cache.unified_cache import BathoCache
from batho.utils.ignore import walk_ignored_filtered
from batho.utils.logging import get_logger
from batho.utils.memory_monitor import large_allocation_scope, memory_monitor

if TYPE_CHECKING:
    from batho.modules.graph.builder.arrow_graph import ArrowGraph
    from batho.modules.graph.builder.protocol import GraphBackend

LOGGER = get_logger(__name__, component="graph.indexer")

# Test-pinned private spellings preserved as local aliases of the public
# resolution-module names (no cross-package private imports).
_BOUNDED_REL_TYPES = BOUNDED_REL_TYPES
_CALLABLE_MEMBER_TYPES = CALLABLE_MEMBER_TYPES
_DOC_LINK_MAX_BYTES = DOC_LINK_MAX_BYTES
_DOC_LINK_MAX_TARGETS = DOC_LINK_MAX_TARGETS
_MEMBER_NAME_SUFFIX_RE_TEMPLATE = MEMBER_NAME_SUFFIX_RE_TEMPLATE
_MRO_MAX_DEPTH = MRO_MAX_DEPTH
_PRUNABLE_METHOD_NAMES = PRUNABLE_METHOD_NAMES
_PY_IDENTIFIER_RE = PY_IDENTIFIER_RE
_PY_RELATIVE_IMPORT_RE = PY_RELATIVE_IMPORT_RE
_RELATIVE_MEMBER_TYPES = RELATIVE_MEMBER_TYPES
_RESOLUTION_CONFIDENCE = RESOLUTION_CONFIDENCE
_STDLIB_MODULE_PREFIXES = STDLIB_MODULE_PREFIXES
_TYPE_CONTAINER_NAMES = TYPE_CONTAINER_NAMES
_TYPE_IDENT_RE = TYPE_IDENT_RE
_TYPE_LIKE_ENTITY_TYPES = TYPE_LIKE_ENTITY_TYPES
_TYPE_NON_TYPE_NAMES = TYPE_NON_TYPE_NAMES
_TYPE_WRAPPER_NAMES = TYPE_WRAPPER_NAMES
_external_qualified_name = external_qualified_name
_member_name_matches = member_name_matches
_pick_type_ident = pick_type_ident
_relative_path_key = relative_path_key
_return_type_name = return_type_name
_signature_param_map = signature_param_map
_single_call_arg_ident = single_call_arg_ident
_ensure_external_endpoint = ensure_external_endpoint
_materialize_external_symbols = materialize_external_symbols
_register_synthesized_external = register_synthesized_external


class CodeGraphIndexer(
    BuildPhasesMixin,
    BuildFinalizeMixin,
    IndexingMixin,
    PostProcessMixin,
    BatchResolutionMixin,
    StubCandidateResolutionMixin,
    ReceiverResolutionMixin,
    PythonRelativeResolutionMixin,
    ResolutionIndexesMixin,
):
    """
    Production code graph indexer for batho-v1.

    Features:
    - AST entity caching with flat-file msgpack: skips unchanged files entirely
    - Parallel extraction with multiprocessing (bypasses GIL for CPU-bound parsing)
    - Per-file exception isolation
    - .gitignore support via pathspec
    - Binary file detection and size guard
    - Cross-file import resolution pass

    Usage::

        indexer = CodeGraphIndexer(cache_path="/path/to/cache")
        graph = indexer.build_graph(
            root="/path/to/repo",
            max_workers=0,  # 0 = auto (cpu_count * 2)
            max_file_size_kb=500,
        )
    """

    def __init__(
        self,
        cache_path: str | None = None,
        root: str | None = None,
        ast_cache_dir: str | None = None,
    ) -> None:
        self.logger = LOGGER
        root_path = Path(root).resolve() if root else None
        self._cache = BathoCache(
            cache_path=cache_path,
            repo_root=root_path,
            ast_cache_dir=ast_cache_dir,
        )
        self._root: Path | None = root_path
        self.build_stats: dict[str, Any] = {}
        self._last_reconstruction: Any = None
        self._unindexed_files: list[tuple[str, str]] = []
        self._indexed_files: list[str] = []
        self._keep_nodes: set[str] = set()
        self._precompiled_hashes: dict[str, str] = {}
        self._resolution_ctx = ResolutionContext()
        self.rule_completion_stats: dict[str, Any] = {
            "evaluated": 0,
            "hits": {},
            "plugins": {},
        }
        self._stub_file_norm: dict[str, str] = {}
        self._bsg_rules_loaded: list | None = None
        self._bsg_rules_fingerprint: str = ""
        self._bsg_rules_stats: dict[str, Any] = {}
        self._bsg_fail_on_rule_error: bool = False
        self._plugin_host: Any = None
        self._plugin_cache_fingerprint: str = ""
        self._graph: Any = None
        self.warnings: list[str] = []

    @property
    def stub_resolutions(self) -> dict[str, tuple[str, float, dict[str, Any]]]:
        """Per-build rewrite channel: stub_id -> resolved target/confidence/meta."""
        return self._resolution_ctx.stub_resolutions

    @property
    def stub_entity_meta(self) -> dict[str, dict[str, Any]]:
        """Per-build stub entity metadata merges consumed at writer finalize."""
        return self._resolution_ctx.stub_entity_meta

    @property
    def _stub_strategy_meta(self) -> dict[str, dict[str, Any]]:
        """Per-build strategy provenance keyed by stub id."""
        return self._resolution_ctx.stub_strategy_meta

    def close(self) -> None:
        """Close the cache database connection to release file locks."""
        self._cache.close()

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - ensures cache is closed."""
        self.close()
        return False

    def _bsg_rules(self) -> list:
        """Lazy-load effective BSG rules once per indexer instance.

        Mirrors the worker-path semantics in
        ``batho.modules.extraction.pipeline`` (workers preload
        ``load_effective_rules`` once per process): entities must carry
        rule metadata *before* ``set_ast`` or the AST cache would persist
        un-enriched entries under a rules-keyed variant.
        Side effect: refreshes ``self._bsg_rules_fingerprint``.
        """
        if self._bsg_rules_loaded is None:
            self._bsg_rules_fingerprint = ""
            rules: list = []
            cfg = resolve_runtime_config(self._root)
            from batho_plugin.rule_engine import effective_rules_config

            rules_cfg = effective_rules_config(cfg)
            self._bsg_fail_on_rule_error = (
                bool(rules_cfg.get("fail_on_rule_error", False))
                if isinstance(rules_cfg, dict)
                else False
            )
            if isinstance(rules_cfg, dict) and rules_cfg.get("enabled", False):
                try:
                    from batho_plugin.rule_engine import (
                        load_effective_rules,
                    )

                    rules, rule_stats = load_effective_rules(
                        rules_cfg,
                        self._root or Path.cwd(),
                        quiet=True,
                    )
                    self._bsg_rules_fingerprint = str(
                        rule_stats.get("rules_fingerprint") or ""
                    )
                    self._bsg_rules_stats = rule_stats
                except Exception as exc:
                    self.logger.warning("bsg_rules_load_failed", error=str(exc))
            self._bsg_rules_loaded = rules
        return self._bsg_rules_loaded

    def _effective_parsing_config(self) -> dict[str, Any]:
        """Return the effective parsing config: bsg.parsing merged with the
        ExtractionConfig flags (extract_parameters / extract_type_parameters).

        Both the parallel pipeline (via bsg_cfg["parsing"]) and index_file
        must derive their AST cache variant from this same merged config so
        cache entries are visible across paths and never served stale.
        """
        cfg = resolve_runtime_config(self._root)
        parsing_cfg = dict(cfg.get("bsg", {}).get("parsing", {}))
        extraction_cfg = cfg.get("extraction", {})
        if "extract_parameters" in extraction_cfg:
            parsing_cfg["extract_parameters"] = extraction_cfg["extract_parameters"]
        if "extract_type_parameters" in extraction_cfg:
            parsing_cfg["extract_type_parameters"] = extraction_cfg[
                "extract_type_parameters"
            ]
        # T5 rationale layer: marker list + case sensitivity flow through to
        # the extractor's parsing config.
        if "rationale_markers" in extraction_cfg:
            parsing_cfg["rationale_markers"] = extraction_cfg["rationale_markers"]
        if "rationale_markers_case_sensitive" in extraction_cfg:
            parsing_cfg["rationale_markers_case_sensitive"] = extraction_cfg[
                "rationale_markers_case_sensitive"
            ]
        return parsing_cfg

    # Entity types that should be registered as global symbols for cross-file
    # resolution. Mirrors rust-analyzer's DefMap and Pyright's binder: every
    # project-defined function/class/method/struct is globally resolvable.
    _GLOBAL_SYMBOL_ENTITY_TYPES = frozenset(
        {
            EntityType.FUNCTION,
            EntityType.METHOD,
            EntityType.CLASS,
            EntityType.STRUCT,
            EntityType.INTERFACE,
            EntityType.ENUM,
            EntityType.TRAIT,
        }
    )

    def _register_project_symbols(
        self,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        root: Path | None = None,
    ) -> int:
        """Register all project-internal definitions as global symbols.

        After extraction, every project-defined function, class, method,
        struct, enum, interface, and trait is registered in the global symbol
        table by both simple name and qualified name (FQN/signature).

        This enables cross-file resolution where a stub references a project
        symbol that was defined in a different file/scope than where it is
        being resolved. Without this, only symbols defined during extraction
        (with an active scope) make it into the ScopeManager.

        Performance: O(n) where n = number of entities. For tokenizers
        (~12k entities) this is <10ms. The ScopeManager uses partitioned
        locks for thread safety.
        """
        # Marker/manifest evidence was reset at the top of build_graph;
        # nothing to reset here — caches live only for the pass duration.
        registered = 0
        for entity in sorted(graph.entities.values(), key=lambda e: e.id):
            if entity.is_contextual_stub:
                continue
            if entity.type not in self._GLOBAL_SYMBOL_ENTITY_TYPES:
                continue
            # Register by simple name
            scope_manager.define_symbol(
                entity.name, entity.id, entity.type.name, is_global=True
            )
            # Register by qualified name if FQN is available
            fqn = entity.fqn
            if fqn and fqn != entity.name:
                scope_manager.define_symbol(
                    fqn, entity.id, entity.type.name, is_global=True
                )
            registered += 1

        # RC-7b: module-path references (`batho.cli.build`, `batho.modules.storage`)
        # need a resolvable entity — mint a MODULE entity per source file.
        file_parts = self._register_module_entities(graph, scope_manager, root=root)
        # RC-7a: `pkg/__init__.py` re-exports (`from .loader import x`) make
        # `pkg.x` resolve to the real `pkg.loader.x` definition.
        reexports = self._register_package_reexports(scope_manager, file_parts)
        if file_parts is not None and (reexports or file_parts.get("_modules")):
            scope_manager.clear_failed_lookups()

        self.logger.info(
            "project_symbols_registered",
            count=registered,
            modules=len((file_parts or {}).get("_modules", [])),
            reexport_aliases=reexports,
        )
        return registered

    # File-classification and re-export tables live in the dedicated
    # reexports module (verified per-language syntax, dependency-light).
    _INIT_STEMS = reexports.INIT_STEMS
    _MODULE_ENTITY_EXTS = reexports.MODULE_ENTITY_EXTS
    _JS_EXTS = reexports.JS_EXTS
    _PY_EXTS = reexports.PY_EXTS
    _RS_INIT_NAMES = reexports.RS_INIT_NAMES

    def _register_module_entities(
        self,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        root: Path | None = None,
    ) -> dict[str, list[str]] | None:
        """Mint a MODULE entity per source file and register its dotted path.

        Refs like ``batho.cli.build`` target the module itself, but no MODULE
        entity exists (Python's extractor emits no file-level entity). The
        minted id ``<prefix>path/to/mod/`` reuses the hierarchical namespace
        scheme (trailing '/' = namespace), consistent with stdlib module ids.
        Entities are keep-listed so orphan pruning cannot delete them.
        Returns {abs_file_path: module_parts} for the re-export pass.
        """
        if root is None:
            # Direct callers (tests, embedders) that never ran build_graph
            # fall back to the ambient root.
            root = get_active_root()
        try:
            root = root.resolve()  # canonicalize symlinked roots (/tmp→/private/tmp)
        except OSError as exc:
            self.logger.debug("module_entity_root_resolve_failed", error=str(exc))
        # Id namespace prefix ("batho <mgr> <name> <ver> ") differs per package
        # in monorepos — derive it per top-level directory from existing
        # project entities. __init__.py files may produce zero entities, so
        # iterate indexed files and fall back to the file's top-dir prefix.
        prefix_by_topdir: dict[str, str] = {}
        for ent in sorted(graph.entities.values(), key=lambda e: e.id):
            if ent.is_contextual_stub or not ent.id.startswith("batho "):
                continue
            ent_path = Path(ent.file)
            try:
                ent_rel = (
                    ent_path.relative_to(root) if ent_path.is_absolute() else ent_path
                )
            except ValueError:
                try:
                    ent_rel = ent_path.resolve().relative_to(root)
                except (ValueError, OSError):
                    continue
            topdir = ent_rel.parts[0] if len(ent_rel.parts) > 1 else ""
            prefix_by_topdir.setdefault(
                topdir, " ".join(ent.id.split(" ", 4)[:4]) + " "
            )
        default_prefix = prefix_by_topdir.get("") or (
            prefix_by_topdir[min(prefix_by_topdir)] if prefix_by_topdir else ""
        )
        if not prefix_by_topdir:
            return {"_modules": []}

        out: dict[str, list[str]] = {"_modules": []}
        for fpath in sorted(self._indexed_files):
            fp = Path(fpath)
            if fp.suffix.lower() not in self._MODULE_ENTITY_EXTS:
                continue
            abs_fp = fp if fp.is_absolute() else (root / fp)
            try:
                rel = abs_fp.relative_to(root)
            except ValueError:
                try:
                    abs_fp = abs_fp.resolve()
                    rel = abs_fp.relative_to(root)
                except (ValueError, OSError):
                    continue
            parts = list(rel.with_suffix("").parts)
            # Compound declaration suffix: index.d.ts → "index.d" → "index"
            # so it hits INIT_STEMS and aliases land under the package name.
            if (
                parts
                and parts[-1].endswith(".d")
                and fp.suffix.lower() in (".ts", ".mts", ".cts")
            ):
                parts[-1] = parts[-1][:-2]
            init_exts = self._INIT_STEMS.get(parts[-1] if parts else "")
            if init_exts and fp.suffix.lower() in init_exts:
                parts = parts[:-1]
            parts = [p for p in parts if p]
            if not parts:
                continue
            prefix = prefix_by_topdir.get(rel.parts[0] if len(rel.parts) > 1 else "")
            if not prefix:
                prefix = default_prefix
            if not prefix:
                continue
            out[str(abs_fp)] = parts
            mod_id = f"{prefix}{'/'.join(parts)}/"
            dotted = ".".join(parts)
            if graph.get_entity(mod_id) is None:
                mod_ent = Entity(
                    type=EntityType.MODULE,
                    name=parts[-1],
                    file=str(abs_fp),
                    start_line=1,
                    end_line=1,
                    signature=dotted,
                    metadata={"synthesized": True, "module_path": dotted},
                    id_override=mod_id,
                )
                graph.add_entity(mod_ent)
                self._keep_nodes.add(mod_id)
            # Register the module path plus every evidence-derived spelling
            # (package-marker chains, manifest roots, configured roots — see
            # package_roots.py). Rust crates additionally get the `crate.`
            # alias for `crate::a::b` refs. Bare single-segment names are
            # skipped: `helper.py` registering bare `helper` would shadow
            # same-named functions (last-write-wins in the symbol map).
            if len(parts) > 1:
                scope_manager.define_symbol(dotted, mod_id, "MODULE", is_global=True)
                for dv in derived_module_variants(root, parts):
                    dv_dotted = ".".join(dv)
                    if dv_dotted != dotted:
                        scope_manager.define_symbol(
                            dv_dotted, mod_id, "MODULE", is_global=True
                        )
                        if fp.suffix.lower() == ".rs":
                            scope_manager.define_symbol(
                                f"crate.{dv_dotted}", mod_id, "MODULE", is_global=True
                            )
            out["_modules"].append(mod_id)
        return out

    def _register_package_reexports(
        self,
        scope_manager: ScopeManager,
        file_parts: dict[str, list[str]] | None,
    ) -> int:
        """Alias package-level names re-exported by package/barrel entry files.

        Delegates to the dedicated reexports module, which holds the verified
        per-language regex tables (Python __init__, JS/TS index barrels, Rust
        pub use, Dart export, Swift @_exported, Scala 3 export, Zig pub const
        @import, Haskell module re-exports, Julia import+export, Elixir
        defdelegate). See batho/modules/graph/builder/reexports.py.
        """
        return reexports.register_package_reexports(
            scope_manager, file_parts, logger=self.logger, root=self._root
        )

    def build_graph(
        self,
        root: str,
        extractor: ASTExtractor | None = None,
        extensions: list[str] | None = None,
        max_workers: int = 0,
        max_file_size_kb: int | None = None,
        verbose: bool = False,
        metrics_callback: Callable[[str, dict[str, Any]], None] | None = None,
        index_id: str | None = None,
        ast_cache_enabled: bool | None = None,
        include_gaps: bool | None = None,
        file_list: list[str] | None = None,
        write_callback: Callable[[str, dict], None] | None = None,
        external_scope_manager: ScopeManager | None = None,
        graph_backend: str | None = None,
        skip_orphan_pruning: bool = False,
        lazy_stub_resolution: bool = False,
        progress_callback: Callable[[int], None] | None = None,
        progress_discovered_callback: Callable[[int], None] | None = None,
        plugin_host: Any = None,
    ) -> "InMemoryGraph | ArrowGraph":
        """
        Walk *root* recursively, index every matching source file, and return
        a populated graph (InMemoryGraph or ArrowGraph depending on backend).

        When *extractor* is None (default), the language is inferred from the
        file extension via the registry — a mixed-language repo is fully indexed
        in a single pass.

        When *file_list* is provided (including an empty list), only those
        specific files are indexed and the directory walk is skipped; an empty
        list indexes nothing. This is used by incremental patch operations.

        Args:
            root: Root directory to walk.
            extractor: Optional explicit extractor (overrides registry).
            extensions: File extensions to include, e.g. [".py", ".ts"].
                        None includes every supported extension.
            max_workers: Number of parallel threads. 0 = auto (cpu_count * 2).
            max_file_size_kb: Skip files larger than this (KB). Default 500KB.
            verbose: Print progress to stdout.
            metrics_callback: Optional callback for metrics collection.
            index_id: Optional index ID to stamp on entities.
            ast_cache_enabled: Optional override for AST cache usage in this run.
            include_gaps: Optional override for gap entities and file snapshots.
            file_list: Optional list of specific file paths to index. When provided,
                       directory walk is skipped and only these files are processed.
            graph_backend: Optional backend override ("auto" | "in-memory" |
                       "arrow"). None resolves from graph.backend config.
            skip_orphan_pruning: When True, skip the orphan node pruning pass.
                       Used by incremental patch operations where only a subset
                       of files are parsed and entities may appear disconnected
                       only because their cross-file relationships are not yet
                       materialized in the batch graph.
            lazy_stub_resolution: Experimental in-memory-only switch. When
                       True on the in-memory backend, skip upfront stub
                       resolution; stubs remain pending and can be resolved
                       on-demand via resolve_stub_on_demand(). Arrow builds
                       force eager resolution (compacted Arrow is read-only)
                       and log lazy_stub_resolution_unsupported_backend.
                       Default: False (eager resolution).
            progress_callback: Optional parent-process sink invoked once per
                       completed file result during extraction (for progress bars).
                       Never invoked from worker processes.
            progress_discovered_callback: Optional sink invoked once with the
                       number of discovered candidate files, after the directory
                       walk / file-list filtering completes.

        Returns:
            Populated graph (compacted ArrowGraph when backend="arrow").

        Raises:
            ValueError: If input parameters are invalid (including an unknown
                graph backend).
            OSError: If root directory doesn't exist or isn't accessible.
        """
        request = BuildRequest(
            root=root,
            extractor=extractor,
            extensions=extensions,
            max_workers=max_workers,
            max_file_size_kb=max_file_size_kb,
            verbose=verbose,
            metrics_callback=metrics_callback,
            index_id=index_id,
            ast_cache_enabled=ast_cache_enabled,
            include_gaps=include_gaps,
            file_list=file_list,
            write_callback=write_callback,
            external_scope_manager=external_scope_manager,
            graph_backend=graph_backend,
            skip_orphan_pruning=skip_orphan_pruning,
            lazy_stub_resolution=lazy_stub_resolution,
            progress_callback=progress_callback,
            progress_discovered_callback=progress_discovered_callback,
            plugin_host=plugin_host,
        )
        runtime = BuildRuntime(
            get_config=resolve_runtime_config,
            walk_ignored=walk_ignored_filtered,
            reset_package_roots=reset_package_root_caches,
            extract=extract_and_emit_parallel,
        )

        self._reset_build_state()
        root_path, cfg, memory_cfg = self._build_prepare(runtime, request)
        warning_threshold_mb = float(memory_cfg.get("warning_threshold_mb", 800.0))
        critical_threshold_mb = float(memory_cfg.get("critical_threshold_mb", 1500.0))

        with memory_monitor(
            "build_graph",
            warning_threshold_mb=warning_threshold_mb,
            critical_threshold_mb=critical_threshold_mb,
        ):
            settings = self._build_settings(
                runtime, root_path, cfg, memory_cfg, request
            )
            candidates = self._build_collect_candidates(runtime, settings)
            actual_workers = self._build_worker_count(settings, len(candidates))
            with large_allocation_scope():
                start_ts = os.times().elapsed if hasattr(os, "times") else 0.0

                graph, _resolved_backend, _staging_dir = self._build_create_backend(
                    settings, len(candidates)
                )
                try:
                    results, extract_errors, merged_audit = self._build_extract(
                        runtime, settings, candidates
                    )
                    scope_manager = self._build_scope_manager(
                        results, request.external_scope_manager, settings.root_path
                    )
                    mat = self._build_materialize(graph, results, settings)
                    outcome = self._build_resolve_and_derive(
                        graph, scope_manager, settings
                    )
                    rule_stats = self._build_rule_telemetry(
                        settings, mat, merged_audit
                    )
                    return self._build_finalize(
                        graph,
                        settings,
                        mat,
                        outcome,
                        rule_stats,
                        candidate_count=len(candidates),
                        actual_workers=actual_workers,
                        extract_errors=extract_errors,
                        start_ts=start_ts,
                    )
                except BaseException:
                    graph.close()
                    raise
