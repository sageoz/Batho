"""batho/modules/graph/builder/build_finalize.py — resolution, rule telemetry, and finalization phases.

Behavior-preserving tail of the former monolithic ``build_graph``
(ARCH-GRAPH-019): registers project symbols, resolves stubs, materializes
external symbols, derives edges, dispatches plugin stages, computes rule
telemetry, prunes/validates, compacts, and records ``build_stats``.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import EntityType, FileSnapshot
from batho.utils.file_io import read_file_bytes
from batho.utils.hash import compute_bytes_hash

from batho.modules.graph.builder.build_context import (
    BuildSettings,
    MaterializationResult,
    ResolutionOutcome,
)
from batho.modules.graph.builder.resolution.external import (
    materialize_external_symbols,
)

if TYPE_CHECKING:
    from batho.modules.extraction.scope_manager import ScopeManager
    from batho.modules.graph.builder.protocol import GraphBackend

class BuildFinalizeMixin:
    """Resolution/derivation, rule telemetry, and finalization phases."""

    logger: Any
    _root: Path | None
    _cache: Any
    _keep_nodes: set[str]
    _unindexed_files: list[tuple[str, str]]
    _indexed_files: list[str]
    _bsg_rules_fingerprint: str
    _bsg_rules_stats: dict[str, Any]
    _bsg_fail_on_rule_error: bool
    _plugin_host: Any
    rule_completion_stats: dict[str, Any]
    stub_entity_meta: dict[str, dict[str, Any]]
    build_stats: dict[str, Any]

    def _dispatch_plugin_stage(
        self,
        stage_name: str,
        event: str,
        graph: "GraphBackend",
        root_path: Path | None,
    ) -> None:
        """Dispatch an engine-owned graph hook stage when hooks exist."""
        if self._plugin_host is None:
            return
        try:
            from batho_plugin import PluginContext, Stage

            stage = getattr(Stage, stage_name)
            if self._plugin_host.has_stage_hooks(stage):
                graph_ctx = PluginContext(
                    file_path="",
                    root_path=root_path if root_path else Path("."),
                    entities=list(graph.entities.values()),
                    relationship_buffer=list(graph.relationships),
                )
                self._plugin_host.dispatch(stage, graph_ctx)
        except Exception as exc:
            self.logger.warning(event, error=str(exc))

    def _effective_lazy_stub_resolution(
        self,
        graph: "GraphBackend",
        requested: bool,
    ) -> bool:
        """Lazy stub resolution is experimental and in-memory only.

        The compacted Arrow backend is read-only, so on-demand resolution
        cannot mutate it after a build. Arrow builds therefore resolve stubs
        eagerly and report the effective flag as False.
        """
        if not requested:
            return False
        from batho.modules.graph.builder.arrow_graph import ArrowGraph

        if isinstance(graph, ArrowGraph):
            self.logger.warning(
                "lazy_stub_resolution_unsupported_backend",
                backend="arrow",
                fallback="eager",
            )
            return False
        return True

    def _build_resolve_and_derive(
        self,
        graph: "GraphBackend",
        scope_manager: "ScopeManager",
        settings: BuildSettings,
    ) -> ResolutionOutcome:
        """Register project symbols, resolve stubs, materialize externals, derive edges."""
        request = settings.request
        root_path = settings.root_path
        lazy_stub_resolution = self._effective_lazy_stub_resolution(
            graph, request.lazy_stub_resolution
        )
        self._effective_lazy_stub_resolution_flag = lazy_stub_resolution
        symbol_resolution_enabled = settings.symbol_resolution_enabled

        # Register all project-internal definitions as global symbols so
        # that stubs referencing project functions/classes/methods defined
        # in other files/scope can be resolved (rust-analyzer DefMap pattern).
        t_project_symbols = time.monotonic()
        self._register_project_symbols(graph, scope_manager, root=root_path)
        project_symbol_ms = (time.monotonic() - t_project_symbols) * 1000
        # Clear failed-lookup cache: new project symbols may resolve
        # stubs that previously failed during extraction.
        scope_manager.clear_failed_lookups()

        # Batch resolve contextual stubs using populated ScopeManager.
        # Phase 5: when lazy_stub_resolution=True, skip upfront resolution.
        t_stub_res = time.monotonic()
        if symbol_resolution_enabled:
            stub_resolved_count, _ = self.resolve_contextual_stubs(
                graph, scope_manager, lazy=lazy_stub_resolution,
            )
            stub_resolution_ms = (time.monotonic() - t_stub_res) * 1000
        else:
            stub_resolved_count = 0
            stub_resolution_ms = 0.0
            self.logger.info(
                "contextual_stub_resolution_skipped",
                enabled=False,
                lazy=lazy_stub_resolution,
            )

        # Materialize EXTERNAL_SYMBOL entities in the graph from the scope
        # manager (after stub resolution so only symbols actually used as
        # resolution targets are kept).
        external_symbol_count = materialize_external_symbols(
            graph, scope_manager
        )

        # Second stub resolution pass: now that EXTERNAL_SYMBOL entities
        # exist in the graph, stubs whose targets were just materialized can
        # be re-resolved. Skipped in lazy mode (on-demand resolution handles it).
        if (
            symbol_resolution_enabled
            and external_symbol_count > 0
            and not lazy_stub_resolution
        ):
            scope_manager.clear_failed_lookups()
            t_stub_res_2 = time.monotonic()
            second_resolved, _ = self.resolve_contextual_stubs(
                graph, scope_manager
            )
            stub_resolved_count += second_resolved
            # Add only the second pass's own duration to avoid double-counting.
            stub_resolution_ms += (time.monotonic() - t_stub_res_2) * 1000

        derived_hierarchy_edges = self._derive_hierarchy_relations(graph)
        derived_overrides_edges = self._derive_override_edges(graph)
        derived_rationale_doc_edges = self._derive_rationale_doc_links(graph)

        # T35: ON_POST_RESOLVE — engine-owned resolution pipeline is complete;
        # hook plugins may observe the resolved graph (no AST).
        self._dispatch_plugin_stage(
            "ON_POST_RESOLVE", "plugin_post_resolve_failed", graph, root_path
        )

        semantic_stats: dict[str, int] = {
            "semantic_tags_added": 0,
            "semantic_edges_added": 0,
        }
        try:
            from batho_plugin.rule_engine import apply_semantic_overlay

            semantic_stats = apply_semantic_overlay(
                graph=graph,
                root_path=root_path,
                logger=self.logger,
            )
        except Exception as exc:
            self.logger.warning("bsg_semantic_stage_failed", error=str(exc))

        # T35: ON_POST_BUILD — semantic overlay applied; hooks observe the
        # final graph state.
        self._dispatch_plugin_stage(
            "ON_POST_BUILD", "plugin_post_build_failed", graph, root_path
        )

        return ResolutionOutcome(
            project_symbol_ms=project_symbol_ms,
            stub_resolved_count=int(stub_resolved_count),
            stub_resolution_ms=stub_resolution_ms,
            external_symbol_count=int(external_symbol_count),
            derived_hierarchy_edges=derived_hierarchy_edges,
            derived_overrides_edges=derived_overrides_edges,
            derived_rationale_doc_edges=derived_rationale_doc_edges,
            semantic_stats=semantic_stats,
            symbol_index_size=scope_manager.global_symbol_count,
        )

    def _build_rule_telemetry(
        self,
        settings: BuildSettings,
        mat: MaterializationResult,
        merged_audit: dict[str, Any],
    ) -> dict[str, Any]:
        """Build per-run rule stats and the rule-stats.v1 payload."""
        from batho_plugin.rule_engine import effective_rules_config

        rules_cfg = effective_rules_config(settings.cfg)
        rule_stats: dict[str, Any] = {
            "enabled": False,
            "rules_loaded": 0,
            "rules_applied": 0,
            "entities_updated": 0,
            "errors": [],
        }
        if rules_cfg and rules_cfg.get("enabled", False):
            rule_stats = {
                "enabled": True,
                "rules_loaded": mat.total_rules_loaded,
                "rules_applied": mat.total_rules_applied,
                "entities_updated": mat.total_entities_tagged,
                "security_audit": merged_audit,
                "errors": [],
            }
        else:
            rule_stats = {
                "enabled": False,
                "rules_loaded": 0,
                "rules_applied": 0,
                "entities_updated": 0,
                "security_audit": merged_audit,
                "errors": [],
            }

        # T05 rule telemetry (rule-stats.v1): per-rule match counts for this
        # run, derived from worker-aggregated hit counts joined back to the
        # loaded RuleDefinitions for plugin/severity/tags attribution.
        rules_payload: dict[str, Any] | None = None
        if rule_stats.get("enabled"):
            loaded_rule_defs = {r.rule_id: r for r in (self._bsg_rules() or [])}
            per_rule = [
                {
                    "rule_id": rule_name,
                    "rule": getattr(loaded_rule_defs.get(rule_name), "name", rule_name),
                    "plugin": getattr(loaded_rule_defs.get(rule_name), "plugin", "") or "",
                    "severity": getattr(loaded_rule_defs.get(rule_name), "severity", "") or "",
                    "entities_matched": hits,
                    "files_touched": mat.total_rule_files.get(rule_name, 0),
                    "tags_emitted": sorted(
                        loaded_rule_defs[rule_name].actions.add_usn_tags
                    ) if rule_name in loaded_rule_defs else [],
                }
                for rule_name, hits in sorted(mat.total_rule_hits.items())
            ]
            plugin_hits: dict[str, int] = {}
            for row in per_rule:
                plugin_hits[row["plugin"]] = (
                    plugin_hits.get(row["plugin"], 0) + row["entities_matched"]
                )
            interception_totals = {
                pid: pdata.get("interceptions", 0)
                for pid, pdata in (merged_audit.get("plugins") or {}).items()
            }
            hits_by_rule = {
                row["rule_id"]: row["entities_matched"] for row in per_rule
            }
            # Every LOADED rule gets a rule_perf entry — rules never evaluated
            # in workers (bidirectional-only or when-gated) have no worker
            # timing but still need plugin attribution for the fitness rollup.
            rule_perf_rows: dict[str, dict[str, Any]] = {}
            for rule_name in sorted(set(mat.total_rule_perf) | set(loaded_rule_defs)):
                perf = mat.total_rule_perf.get(rule_name) or {}
                match_calls = int(perf.get("match_calls") or 0)
                total_ns = int(perf.get("total_ns") or 0)
                rule_perf_rows[rule_name] = {
                    "plugin": getattr(
                        loaded_rule_defs.get(rule_name), "plugin", ""
                    ) or "",
                    "hits": int(hits_by_rule.get(rule_name, 0)),
                    "match_calls": match_calls,
                    "total_ns": total_ns,
                    "avg_ns": int(total_ns / match_calls)
                    if match_calls and total_ns
                    else 0,
                }
            rules_payload = {
                "schema_version": "rule-stats.v1",
                "rules_fingerprint": self._bsg_rules_fingerprint,
                "rules_loaded": mat.total_rules_loaded,
                "rules_loaded_names": sorted(loaded_rule_defs),
                "entities_updated": mat.total_entities_tagged,
                "rule_hits": hits_by_rule,
                "plugin_hits": plugin_hits,
                "rule_perf": rule_perf_rows,
                "interception_totals": interception_totals,
                "plugin_files": self._bsg_rules_stats.get("plugin_files") or {},
                "per_rule": per_rule,
            }
        rule_stats["rule_stats_payload"] = rules_payload
        return rule_stats

    def _build_finalize(
        self,
        graph: "GraphBackend",
        settings: BuildSettings,
        mat: MaterializationResult,
        outcome: ResolutionOutcome,
        rule_stats: dict[str, Any],
        candidate_count: int,
        actual_workers: int,
        extract_errors: int,
        start_ts: float,
    ) -> "GraphBackend":
        """Prune, validate, compact, record build_stats, and persist snapshots."""
        request = settings.request
        root = request.root
        lazy_stub_resolution = getattr(
            self, "_effective_lazy_stub_resolution_flag", False
        )

        if request.skip_orphan_pruning:
            orphan_pruned_count = 0
            self.logger.info("orphan_pruning_skipped", reason="patch_mode")
        else:
            orphan_pruned_count = self.prune_orphan_nodes(graph)
        consistency_issues, cycle_counts, broken_relationships, cycle_fatal = (
            self._collect_consistency_issues(graph)
        )
        import_cycle_count = cycle_counts.get("imports", 0)
        inherit_cycle_count = cycle_counts.get("inherits", 0)

        # Post-extraction rule completion pass — MUST run pre-compact:
        # the compacted Arrow backend is read-only.
        self.rule_completion_stats = {"evaluated": 0, "hits": {}, "plugins": {}}
        try:
            from batho.modules.graph.rule_completion import (
                run_rule_completion_pass,
            )

            rc_rules = self._bsg_rules() or []
            if rc_rules:
                self.rule_completion_stats = run_rule_completion_pass(
                    graph,
                    rc_rules,
                    Path(root),
                    stub_meta_channel=self.stub_entity_meta,
                    fail_on_rule_error=self._bsg_fail_on_rule_error,
                )
        except Exception as exc:
            self.logger.warning("rule_completion_pass_failed", error=str(exc))

        # All post-processing complete: compact Arrow backend into its
        # memory-mapped read-only form (no-op for the in-memory backend).
        graph.compact()

        elapsed = (
            (os.times().elapsed if hasattr(os, "times") else 0.0) - start_ts
            if start_ts
            else None
        )
        errors = mat.errors + extract_errors

        self.build_stats = {
            "files_candidates": candidate_count,
            "files_parsed": mat.files_parsed,
            "files_skipped": mat.files_skipped,
            "files_cached": mat.files_cached,
            "errors": errors,
            "entity_count": len(graph.entities),
            "relationship_count": len(graph.relationships),
            "elapsed_seconds": elapsed,
            "workers_used": actual_workers,
            "symbol_resolution_enabled": bool(settings.symbol_resolution_enabled),
            "symbol_index_size": outcome.symbol_index_size,
            "import_cycle_count": int(import_cycle_count),
            "inherit_cycle_count": int(inherit_cycle_count),
            "orphan_pruned_count": int(orphan_pruned_count),
            "graph_consistency_issue_count": len(consistency_issues),
            # FIX 8: entity_ids_by_type avoids full O(E) entity scans.
            "unresolved_entities_count": (
                len(graph.entity_ids_by_type(EntityType.UNRESOLVED))
                + len(graph.entity_ids_by_type(EntityType.EXTERNAL_SYMBOL))
            ),
            "unresolved_pruned_count": sum(
                1
                for etype in (EntityType.EXTERNAL_SYMBOL, EntityType.UNRESOLVED)
                for e in graph.entities_by_type(etype)
                if e.is_contextual_stub
                and e.metadata.get("stub_resolution_state") == "pruned"
            ),
            "unresolved_resolved_count": outcome.stub_resolved_count,
            "external_symbol_count": outcome.external_symbol_count,
            # Phase 5: per-phase timing metrics (milliseconds)
            "project_symbol_ms": round(outcome.project_symbol_ms, 1),
            "stub_resolution_ms": round(outcome.stub_resolution_ms, 1),
            "lazy_stub_resolution": bool(lazy_stub_resolution),
            "derived_hierarchy_edges": outcome.derived_hierarchy_edges,
            "derived_overrides_edges": outcome.derived_overrides_edges,
            "derived_rationale_doc_edges": outcome.derived_rationale_doc_edges,
            "semantic_tags_added": int(
                outcome.semantic_stats.get("semantic_tags_added", 0)
            ),
            "semantic_edges_added": int(
                outcome.semantic_stats.get("semantic_edges_added", 0)
            ),
            "rules_enabled": bool(rule_stats.get("enabled", False)),
            "rules_loaded": int(rule_stats.get("rules_loaded", 0)),
            "rules_applied": int(rule_stats.get("rules_applied", 0)),
            "entities_rule_tagged": int(rule_stats.get("entities_updated", 0)),
            "rules": rule_stats,
            "security_audit": rule_stats.get("security_audit"),
            "include_gaps": settings.include_gaps_flag,
        }

        self.logger.info(
            "build_graph_complete",
            root=root,
            **self.build_stats,
        )

        if request.metrics_callback:
            try:
                request.metrics_callback("batho.index", self.build_stats)
            except Exception as exc:
                self.logger.warning("metrics_callback_failed", error=str(exc))

        if request.verbose:
            self.logger.info(
                "index_verbose_summary",
                files_parsed=mat.files_parsed,
                entity_count=len(graph.entities),
                files_skipped=mat.files_skipped,
                files_cached=mat.files_cached,
            )

        # Write snapshots for unindexed files to cache (Bug 1 & Bug 5 Fix)
        if settings.bsg_cache_cfg.get("enabled", True):
            for abs_path_str, rel in self._unindexed_files:
                try:
                    abs_path = Path(abs_path_str)
                    if abs_path.exists():
                        stat_info = abs_path.stat()
                        size = stat_info.st_size
                        content = read_file_bytes(
                            abs_path_str,
                            max_size_kb=settings.configured_max_file_size_kb,
                            detect_binary=True,
                        )
                        if content is not None:
                            content_hash = compute_bytes_hash(content)
                            existing_snap = self._cache.get_file_snapshot(
                                abs_path_str
                            ) or self._cache.get_file_snapshot(rel)
                            if (
                                existing_snap is None
                                or existing_snap.file_hash != content_hash
                            ):
                                snap = FileSnapshot.create_opaque(
                                    file_path=abs_path_str,
                                    content=content,
                                    file_size=size,
                                )
                                self._cache.set_file_snapshot(snap)
                except Exception as exc:
                    self.logger.warning(
                        "failed_to_write_opaque_snapshot",
                        filepath=abs_path_str,
                        error=str(exc),
                    )

        # Validate graph consistency before returning
        if consistency_issues:
            self.logger.warning(
                "initial_graph_consistency_issues",
                issue_count=len(consistency_issues),
            )
            if broken_relationships and (
                settings.strict_mode or settings.fail_on_warning
            ):
                raise RuntimeError(
                    "Initial graph build produced inconsistent relationships"
                )
            if (import_cycle_count or inherit_cycle_count) and (
                cycle_fatal or settings.strict_mode or settings.fail_on_warning
            ):
                raise RuntimeError(
                    "Initial graph build detected cyclic dependencies"
                )

        self._indexed_files = mat.indexed_files
        self._graph = graph
        return graph
