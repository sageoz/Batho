"""batho/modules/graph/builder/resolution/batch.py — batch and on-demand stub resolution.

Owns the batch resolution pass, on-demand single-stub resolution, confidence
policy lookup, and conservative pruning. Per-build channels live in
``ResolutionContext``; per-graph maps invalidate through graph revisions.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.resolution.common import (
    _PRUNABLE_METHOD_NAMES,
    _RESOLUTION_CONFIDENCE,
)
from batho.modules.graph.builder.resolution.context import (
    cache_entry,
    cache_matches,
    graph_revision_key,
)

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


class BatchResolutionMixin:
    """Batch/on-demand resolution orchestration and pruning policy."""

    logger: Any
    _stub_file_norm: dict[str, str]
    _plugin_host: Any
    _resolution_ctx: Any
    stub_resolutions: dict[str, tuple[str, float, dict[str, Any]]]
    stub_entity_meta: dict[str, dict[str, Any]]
    _stub_strategy_meta: dict[str, dict[str, Any]]

    def resolve_contextual_stubs(
        self,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lazy: bool = False,
    ) -> tuple[int, int]:
        """Resolve contextual stubs in the graph using the global ScopeManager.

        Returns:
            (resolved_count, unresolved_count)

        Phase 4 additions:
        - Confidence scoring: each resolved stub is tagged with
          ``resolution_confidence`` and ``resolution_strategy`` in its metadata.
        - Conservative pruning: unresolved stubs whose target is a common
          stdlib method name on an unknown receiver type are marked as
          ``stub_resolution_state: "pruned"`` instead of left as pending gaps.

        Phase 5 additions:
        - Lazy mode (experimental, in-memory graphs only): when
          ``lazy=True``, stubs are not resolved upfront and can be resolved
          on-demand via :meth:`resolve_stub_on_demand`. Arrow builds force
          eager resolution because a compacted ArrowGraph is read-only; a
          compacted graph never raises here — resolution is skipped with a
          warning.
        """
        is_arrow_backend = hasattr(graph, "_compacted")
        if lazy and is_arrow_backend:
            self.logger.warning(
                "lazy_stub_resolution_unsupported_backend",
                backend="arrow",
                fallback="eager",
            )
            lazy = False
        self.logger.info("resolving_contextual_stubs", lazy=lazy)
        # T13: stubs are EXTERNAL_SYMBOL entities; legacy in-memory graphs may
        # still carry UNRESOLVED stubs, so collect from both buckets. The
        # is_contextual_stub check (unresolved: ID prefix) filters out the
        # scope-manager materialized EXTERNAL_SYMBOL entities.
        stubs = [
            ent
            for etype in (EntityType.EXTERNAL_SYMBOL, EntityType.UNRESOLVED)
            for ent in graph.entities_by_type(etype)
            if ent.is_contextual_stub
        ]
        stubs.sort(key=lambda ent: ent.id)
        self.logger.info("stubs_found_in_graph", count=len(stubs))
        if getattr(graph, "_compacted", False):
            pending = sum(
                1
                for s in stubs
                if s.metadata.get("stub_resolution_state") not in ("resolved", "pruned")
            )
            self.logger.warning(
                "stub_resolution_skipped_compacted_graph",
                stubs_found=len(stubs),
                unresolved=pending,
            )
            return 0, pending

        # Phase 5: Lazy mode — skip upfront resolution entirely.
        # Stubs will be resolved on-demand by resolve_stub_on_demand().
        if lazy:
            pending = sum(
                1
                for s in stubs
                if s.metadata.get("stub_resolution_state") not in ("resolved", "pruned")
            )
            self.logger.info(
                "contextual_stub_resolution_complete",
                stubs_found=len(stubs),
                resolved=0,
                unresolved=pending,
                pruned=0,
                lazy=True,
            )
            return 0, pending

        resolved_count = 0
        unresolved_count = 0
        ambiguous_count = 0
        stub_to_target: dict[str, str] = {}
        # Phase 4: track resolution strategy per stub for confidence scoring
        stub_to_strategy: dict[str, str] = {}
        # T08: track ambiguous resolution metadata per stub
        stub_to_ambiguous: dict[str, dict[str, Any]] = {}
        # T34: stale provenance from an earlier pass can never leak — the
        # side-channel is consumed within each stub's own resolution call.
        self._stub_strategy_meta.clear()

        # T1: per-file parameter-annotation cache (Source 4b fallback) and
        # the assignment-binding map (Source 5): ``{(caller_scope, var):
        # [(line, callee_target_id, inner_callee)]}`` from `assigned_to`
        # edge metadata. The line (edge ``line_number``) orders bindings so
        # the latest assignment at or before a call site wins.
        _file_param_type_cache: dict[str, dict[str, str]] = {}
        _assigned_by_scope_var: dict[
            tuple[str, str], list[tuple[int | None, str, str | None]]
        ] = defaultdict(list)
        for rel in graph.relationships:
            _md = rel.metadata or {}
            _bound = _md.get("assigned_to")
            if _bound and rel.source_id:
                _assigned_by_scope_var[(rel.source_id, _bound)].append(
                    (_md.get("line_number"), rel.target_id, _md.get("assigned_inner"))
                )

        # Sibling index for the sibling_module strategy: attribute refs like
        # pydantic.Field(...) split into sibling stubs ("pydantic" + "Field")
        # under one caller_scope rather than a stub->stub chain, so the
        # parent_chain strategy never sees them. Index once; O(1) per stub.
        siblings_by_scope: dict[str, list[Entity]] = defaultdict(list)
        for s in stubs:
            sib_scope = s.metadata.get("caller_scope")
            if sib_scope:
                siblings_by_scope[sib_scope].append(s)

        for stub in stubs:
            # Stubs already resolved/pruned in an earlier pass are terminal —
            # the second pass exists only to reach newly-materialized
            # EXTERNAL_SYMBOL targets, not to re-run the pipeline.
            if stub.metadata.get("stub_resolution_state") in ("resolved", "pruned"):
                continue
            caller_scope = stub.metadata.get("caller_scope")
            target_name = stub.metadata.get("target_name")
            self.logger.debug(
                "checking_stub",
                stub_id=stub.id,
                target_name=target_name,
                caller_scope=caller_scope,
            )
            if not target_name:
                continue

            resolved_info, strategy, all_candidates = (
                self._resolve_stub_with_candidates(
                    stub,
                    graph,
                    scope_manager,
                    siblings_by_scope,
                    _file_param_type_cache,
                    _assigned_by_scope_var,
                )
            )

            if resolved_info:
                self.logger.debug(
                    "stub_resolved", stub_id=stub.id, target_id=resolved_info.symbol_id
                )
                stub_to_target[stub.id] = resolved_info.symbol_id
                stub_to_strategy[stub.id] = strategy
                # T08: Check for ambiguous resolution (cheap set-difference on
                # pre-computed candidates — no re-resolution needed)
                _confidence, amb_meta = self._check_ambiguity(
                    resolved_info, strategy, all_candidates
                )
                # T34: strategy provenance (module_attribute_bounded's
                # bounded_attribute) merges into the same persisted channel.
                # Ambiguity stays ambiguity-only: provenance alone must not
                # flip the strategy to "ambiguous".
                extra_meta = self._stub_strategy_meta.pop(stub.id, None)
                if getattr(resolved_info, "is_heuristic", False):
                    extra_meta = dict(extra_meta or {})
                    extra_meta["external_unverified"] = True
                if amb_meta:
                    if extra_meta:
                        amb_meta = {**amb_meta, **extra_meta}
                    stub_to_strategy[stub.id] = "ambiguous"
                    stub_to_ambiguous[stub.id] = amb_meta
                    ambiguous_count += 1
                    self.logger.debug(
                        "stub_ambiguous",
                        stub_id=stub.id,
                        target_id=resolved_info.symbol_id,
                        candidates=amb_meta.get("ambiguous_candidates"),
                    )
                elif extra_meta:
                    stub_to_ambiguous[stub.id] = extra_meta
                resolved_count += 1
            else:
                unresolved_count += 1

        # Chain compression: resolution may (legitimately, via legacy or
        # third-party paths) land on a target that is itself a pending
        # stub. Follow stub_to_target to a fixpoint so a single rewrite
        # hop in the writer lands on a real entity; cycles and chains
        # that never terminate in a non-stub are dropped (counted as
        # unresolved).
        _MAX_CHAIN_HOPS = 8
        compressed: dict[str, str] = {}
        for stub_id in list(stub_to_target):
            target_id = stub_to_target[stub_id]
            hops = 0
            seen_chain = {stub_id}
            while target_id.startswith("unresolved:") and hops < _MAX_CHAIN_HOPS:
                if target_id in seen_chain:
                    target_id = ""
                    break
                seen_chain.add(target_id)
                next_id = stub_to_target.get(target_id)
                if next_id is None:
                    break
                target_id = next_id
                hops += 1
            if target_id and not target_id.startswith("unresolved:"):
                compressed[stub_id] = target_id
            else:
                resolved_count -= 1
                unresolved_count += 1
        if len(compressed) != len(stub_to_target):
            self.logger.info(
                "stub_resolution_chains_compressed",
                kept=len(compressed),
                dropped=len(stub_to_target) - len(compressed),
            )
            stub_to_target = compressed

        # Phase 4: Set confidence on resolved relationships
        new_relationships = []
        for rel in graph.relationships:
            if rel.target_id in stub_to_target:
                strategy = stub_to_strategy.get(rel.target_id, "exact_match")
                confidence = self._resolution_confidence_map().get(strategy, 0.5)
                # T08: Add ambiguous metadata to the relationship
                amb_meta = stub_to_ambiguous.get(rel.target_id, {})
                new_rel = rel._evolve(
                    target_id=stub_to_target[rel.target_id],
                    confidence=confidence,
                )
                if amb_meta:
                    updated_rel_meta = dict(new_rel.metadata or {})
                    updated_rel_meta.update(amb_meta)
                    new_rel = new_rel._evolve(metadata=updated_rel_meta)
                new_relationships.append(new_rel)
            else:
                new_relationships.append(rel)

        graph.update_relationships(new_relationships)
        self._resolution_ctx.lazy_hierarchy_evidence = None

        # Phase 4: Tag resolved stubs with confidence and resolution strategy
        for stub_id, target_id in stub_to_target.items():
            stub = graph.get_entity(stub_id)
            if stub:
                strategy = stub_to_strategy.get(stub_id, "exact_match")
                updated_meta = dict(stub.metadata)
                updated_meta["stub_resolution_state"] = "resolved"
                updated_meta["resolved_target_id"] = target_id
                updated_meta["resolution_strategy"] = strategy
                updated_meta["resolution_confidence"] = (
                    self._resolution_confidence_map().get(strategy, 0.5)
                )
                # T08: Add ambiguous metadata to the stub
                amb_meta = stub_to_ambiguous.get(stub_id)
                if amb_meta:
                    updated_meta.update(amb_meta)
                graph.update_entity(stub_id, stub._evolve(metadata=updated_meta))

        # Record the rewrite set for persistence: the stored per-file rels
        # were written during extraction with "unresolved:" targets, before
        # this resolution pass ran. The orchestrator applies this map to the
        # run's rels_views rows at writer finalize time.
        for stub_id, target_id in stub_to_target.items():
            strategy = stub_to_strategy.get(stub_id, "exact_match")
            meta: dict[str, Any] = dict(stub_to_ambiguous.get(stub_id) or {})
            meta["resolution_strategy"] = strategy
            confidence = self._resolution_confidence_map().get(strategy, 0.5)
            self.stub_resolutions[stub_id] = (target_id, confidence, meta)
            # Entity-row half of the T5 contract: the same state the in-memory
            # stub entity was just tagged with, persisted into agent_views.
            entity_meta = dict(stub_to_ambiguous.get(stub_id) or {})
            entity_meta.update(
                {
                    "stub_resolution_state": "resolved",
                    "resolved_target_id": target_id,
                    "resolution_strategy": strategy,
                    "resolution_confidence": confidence,
                }
            )
            self.stub_entity_meta[stub_id] = entity_meta

        # Phase 4: Conservative pruning — mark common stdlib method names on
        # unknown receiver types as "pruned" instead of leaving them as
        # unresolved gaps. This reduces graph noise without hiding genuine
        # resolution failures (Eclipse CDT pattern).
        pruned_count = 0
        for stub in stubs:
            if stub.id in stub_to_target:
                continue  # Already resolved
            if self._should_prune_stub(stub):
                updated_meta = dict(stub.metadata)
                updated_meta["stub_resolution_state"] = "pruned"
                updated_meta["prune_reason"] = "common_method_unknown_receiver"
                updated_meta["resolution_confidence"] = 0.0
                updated_meta["resolution_strategy"] = "unresolved"
                graph.update_entity(stub.id, stub._evolve(metadata=updated_meta))
                self.stub_entity_meta[stub.id] = {
                    "stub_resolution_state": "pruned",
                    "prune_reason": "common_method_unknown_receiver",
                    "resolution_strategy": "unresolved",
                    "resolution_confidence": 0.0,
                }
                pruned_count += 1
                unresolved_count -= 1

        self.logger.info(
            "contextual_stub_resolution_complete",
            stubs_found=len(stubs),
            resolved=resolved_count,
            unresolved=unresolved_count,
            pruned=pruned_count,
            ambiguous=ambiguous_count,
        )

        return resolved_count, unresolved_count

    def resolve_stub_on_demand(
        self,
        stub_id: str,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
    ) -> str | None:
        """Resolve a single stub on demand — called by graph queries.

        Implements rust-analyzer's on-demand evaluation pattern (Phase 5):
        - Check if already resolved (cache hit)
        - If not, run the full resolution pipeline for this single stub
        - Cache the result in stub metadata

        This avoids resolving thousands of stubs upfront; only resolves what
        queries actually need.

        Returns:
            The resolved target entity ID, or None if the stub could not be
            resolved, is not a contextual stub, or the graph is read-only
            (compacted ArrowGraph: logged and skipped without mutation).
        """
        stub = graph.get_entity(stub_id)
        if not stub or not stub.is_contextual_stub:
            return None

        # Cache hit — already resolved
        if stub.metadata.get("stub_resolution_state") == "resolved":
            return stub.metadata.get("resolved_target_id")

        # Already pruned — nothing to do
        if stub.metadata.get("stub_resolution_state") == "pruned":
            return None

        if getattr(graph, "_compacted", False):
            self.logger.warning(
                "stub_resolution_skipped_compacted_graph",
                stub_id=stub_id,
            )
            return None

        # Lazy-path parity: Source-4b/5 and the sibling-module join need the
        # same per-build maps the batch pass constructs — build them once per
        # graph (keyed by identity; holding the graph ref keeps the id valid)
        # and reuse across on-demand calls.
        ctx = self._resolution_ctx
        version = graph_revision_key(graph, include_relationships=True)
        maps = ctx.lazy_resolution_maps
        if cache_matches(maps, graph, version):
            _file_param_type_cache, _assigned_by_scope_var, siblings_by_scope = maps[2]
        else:
            _file_param_type_cache = {}
            _assigned_by_scope_var: dict[
                tuple[str, str], list[tuple[int | None, str, str | None]]
            ] = defaultdict(list)
            siblings_by_scope: dict[str, list[Entity]] = defaultdict(list)
            for rel in graph.relationships:
                _md = rel.metadata or {}
                _bound = _md.get("assigned_to")
                if _bound and rel.source_id:
                    _assigned_by_scope_var[(rel.source_id, _bound)].append(
                        (
                            _md.get("line_number"),
                            rel.target_id,
                            _md.get("assigned_inner"),
                        )
                    )
            for etype in (EntityType.EXTERNAL_SYMBOL, EntityType.UNRESOLVED):
                for s in sorted(graph.entities_by_type(etype), key=lambda ent: ent.id):
                    if s.is_contextual_stub:
                        sib_scope = s.metadata.get("caller_scope")
                        if sib_scope:
                            siblings_by_scope[sib_scope].append(s)
            ctx.lazy_resolution_maps = cache_entry(
                graph,
                version,
                (_file_param_type_cache, _assigned_by_scope_var, siblings_by_scope),
            )

        # Run resolution pipeline for this single stub (collects candidates
        # for ambiguity detection in a single pass — no re-resolution)
        resolved_info, strategy, all_candidates = self._resolve_stub_with_candidates(
            stub,
            graph,
            scope_manager,
            siblings_by_scope,
            _file_param_type_cache,
            _assigned_by_scope_var,
        )

        if resolved_info:
            updated_meta = dict(stub.metadata)
            updated_meta["stub_resolution_state"] = "resolved"
            updated_meta["resolved_target_id"] = resolved_info.symbol_id
            # T08: Check for ambiguous resolution (cheap set-difference)
            _confidence, amb_meta = self._check_ambiguity(
                resolved_info, strategy, all_candidates
            )
            # T34: strategy provenance (module_attribute_bounded's
            # bounded_attribute) rides the same channel as ambiguity
            # metadata into the stub entity's persisted state.
            extra_meta = self._stub_strategy_meta.pop(stub.id, None)
            if getattr(resolved_info, "is_heuristic", False):
                extra_meta = dict(extra_meta or {})
                extra_meta["external_unverified"] = True
            if amb_meta:
                strategy = "ambiguous"
                updated_meta.update(amb_meta)
            if extra_meta:
                updated_meta.update(extra_meta)
            updated_meta["resolution_strategy"] = strategy
            updated_meta["resolution_confidence"] = (
                self._resolution_confidence_map().get(strategy, 0.5)
            )
            graph.update_entity(stub.id, stub._evolve(metadata=updated_meta))
            return resolved_info.symbol_id

        # Try pruning — if it's a common method name on unknown receiver,
        # mark as pruned rather than leaving as pending
        if self._should_prune_stub(stub):
            updated_meta = dict(stub.metadata)
            updated_meta["stub_resolution_state"] = "pruned"
            updated_meta["prune_reason"] = "common_method_unknown_receiver"
            updated_meta["resolution_confidence"] = 0.0
            updated_meta["resolution_strategy"] = "unresolved"
            graph.update_entity(stub.id, stub._evolve(metadata=updated_meta))

        return None

    def _resolution_confidence_map(self) -> dict[str, float]:
        """T18: resolution confidence table — plugin policy data when a host
        is active, else the engine constant (byte-identical mirror)."""
        cached = self._resolution_ctx.cached_resolution_confidence
        if cached is not None:
            return cached
        host = getattr(self, "_plugin_host", None)
        resolved = _RESOLUTION_CONFIDENCE
        if host is not None:
            try:
                m = host.get_map("strategy_confidence")
                if m:
                    resolved = dict(m)
            except Exception as exc:
                self.logger.debug("pack_strategy_confidence_failed", error=str(exc))
        self._resolution_ctx.cached_resolution_confidence = resolved
        return resolved

    def _prunable_methods_set(self) -> frozenset[str]:
        """T18: prunable method names — plugin policy data when a host is
        active, else the engine constant (byte-identical mirror)."""
        cached = self._resolution_ctx.cached_prunable_methods
        if cached is not None:
            return cached
        host = getattr(self, "_plugin_host", None)
        resolved = _PRUNABLE_METHOD_NAMES
        if host is not None:
            try:
                s = host.get_set("prunable_methods")
                if s:
                    resolved = frozenset(s)
            except Exception as exc:
                self.logger.debug("pack_prunable_methods_failed", error=str(exc))
        self._resolution_ctx.cached_prunable_methods = resolved
        return resolved

    def _should_prune_stub(self, stub: Entity) -> bool:
        """Conservative pruning of common method names on unknown types.

        Pruning rules (Eclipse CDT pattern):
        1. Don't prune resolved stubs — they have a resolution target
        2. Prune stubs whose target is a common method name (unwrap, clone,
           map, etc.) AND whose receiver type is unknown — these are stdlib
           methods that don't need to be tracked as unresolved gaps
        3. Don't prune stubs with a known receiver type but unresolved method
           — that's a real gap worth keeping for investigation

        This reduces graph noise without hiding genuine resolution failures.
        """
        # Don't prune already-resolved stubs
        if stub.metadata.get("stub_resolution_state") == "resolved":
            return False

        # T08: Don't prune ambiguous stubs — they are kept for manual review
        if stub.metadata.get("ambiguous"):
            return False

        target_name = stub.metadata.get("target_name", "")

        # Extract the method name (last segment after the dot)
        if "." in target_name:
            method_name = target_name.rsplit(".", 1)[-1]
        else:
            method_name = target_name

        if method_name in self._prunable_methods_set():
            # Stdlib method on an unknown type — the stub's `receiver_type`
            # metadata key is never written by extraction, so the receiver
            # type is always unknown here. Safe to prune.
            return True

        return False  # Keep for investigation
