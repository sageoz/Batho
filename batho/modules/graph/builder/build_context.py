"""batho/modules/graph/builder/build_context.py — typed build-phase data flow.

Small immutable request/settings/runtime carriers plus the mutable
per-materialization counters, so ``build_graph`` phases exchange explicit
values instead of sharing dozens of rebinding locals (ARCH-GRAPH-019).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


def resolve_runtime_config(root: Path | None) -> dict[str, Any]:
    """Resolve effective config from an explicit root (no ambient default).

    ``None`` is reserved for legacy direct-callers that already bound the
    active root explicitly; normal build/indexer paths always pass the root.
    """
    from batho.core.config import get_config_cached, get_config_for_root

    if root is None:
        return get_config_cached()
    return get_config_for_root(root)


@dataclass(frozen=True, slots=True)
class BuildRuntime:
    """Process dependencies injected from the orchestrating module.

    Injected callables preserve module-level patch points used by tests
    (config loader, directory walker, package-root reset, extraction entry).
    """

    get_config: Callable[[Path | None], dict[str, Any]]
    walk_ignored: Callable[..., Any]
    reset_package_roots: Callable[[], None]
    extract: Callable[..., Any]


@dataclass(frozen=True, slots=True)
class BuildRequest:
    """Validated-caller-visible build_graph arguments (one per parameter)."""

    root: str
    extractor: Any = None
    extensions: list[str] | None = None
    max_workers: int = 0
    max_file_size_kb: int | None = None
    verbose: bool = False
    metrics_callback: Callable[[str, dict[str, Any]], None] | None = None
    index_id: str | None = None
    ast_cache_enabled: bool | None = None
    include_gaps: bool | None = None
    file_list: list[str] | None = None
    write_callback: Callable[[str, dict], None] | None = None
    external_scope_manager: Any = None
    graph_backend: str | None = None
    skip_orphan_pruning: bool = False
    # Experimental: in-memory backend only; Arrow builds force eager resolution.
    lazy_stub_resolution: bool = False
    progress_callback: Callable[[int], None] | None = None
    progress_discovered_callback: Callable[[int], None] | None = None
    plugin_host: Any = None


@dataclass(frozen=True, slots=True)
class BuildSettings:
    """Resolved config/policy values for one build pass."""

    request: BuildRequest
    root_path: Path
    cfg: dict[str, Any]
    memory_cfg: dict[str, Any]
    configured_max_file_size_kb: int
    configured_max_workers: int
    max_indexed_files_cap: int | None
    fail_on_warning: bool
    strict_mode: bool
    ext_set: frozenset[str] | None
    bsg_cfg: dict[str, Any]
    bsg_cache_cfg: dict[str, Any]
    include_gaps_flag: bool
    symbol_resolution_enabled: bool
    ignore_spec: Any
    max_per_worker_mb: float
    rss_flush_threshold_mb: float


@dataclass(slots=True)
class MaterializationResult:
    """Counters and worker-aggregated telemetry from result materialization."""

    files_parsed: int = 0
    files_skipped: int = 0
    files_cached: int = 0
    errors: int = 0
    indexed_files: list[str] = field(default_factory=list)
    total_rules_applied: int = 0
    total_entities_tagged: int = 0
    total_rules_loaded: int = 0
    total_rule_perf: dict[str, dict[str, int]] = field(default_factory=dict)
    total_rule_hits: dict[str, int] = field(default_factory=dict)
    total_rule_files: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ResolutionOutcome:
    """Post-materialization resolution/derivation timings and counts."""

    project_symbol_ms: float
    stub_resolved_count: int
    stub_resolution_ms: float
    external_symbol_count: int
    derived_hierarchy_edges: int
    derived_overrides_edges: int
    derived_rationale_doc_edges: int
    semantic_stats: dict[str, int]
    symbol_index_size: int
