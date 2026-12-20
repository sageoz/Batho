"""batho/modules/graph/builder/updater.py — incremental in-memory graph updater.

Transactional per-file mutation helper for :class:`InMemoryGraph`. The
production patch path rebuilds a batch graph through ``CodeGraphIndexer``;
this class remains the single-owner mutation utility for direct callers
and validation.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from batho.core.config import get_config_cached
from batho.core.schemas import EntityType, GraphConsistencyError
from batho.utils.file_io import read_file_bytes
from batho.utils.logging import get_logger

from batho.modules.graph.builder.memory_graph import InMemoryGraph

if TYPE_CHECKING:
    from batho.modules.extraction.extractor import ASTExtractor
    from batho.modules.graph.builder.protocol import GraphBackend

LOGGER = get_logger(__name__, component="graph.incremental_updater")


class IncrementalGraphUpdater:
    """
    Handles incremental updates to the InMemoryGraph for modified files.

    Provides methods to update entities for changed files without full rebuild.
    Maintains graph consistency and handles edge cases like missing files and parse errors.
    """

    def __init__(self) -> None:
        self.logger = LOGGER

    def update_entities_for_file(
        self,
        graph: InMemoryGraph,
        file_path: str,
        extractor: ASTExtractor,
    ) -> None:
        """
        Update entities for a modified file.

        Removes existing entities for the file and re-parses to add new ones.
        Handles parse errors gracefully by logging and leaving graph unchanged.

        Atomicity contract (BUG-02): ``remove_entities_for_file`` and the
        mutation phase of ``add_entities_for_file`` each acquire
        ``graph._lock`` (a reentrant ``RLock``) so that neither phase exposes
        a partially-mutated graph to concurrent readers. The two phases are
        not held under a *single* lock acquisition because file I/O and
        parsing happen between them; under the single-threaded patch
        orchestrator this is safe, and each phase is individually atomic.

        Args:
            graph: The InMemoryGraph to update
            file_path: Absolute path to the modified file
            extractor: ASTExtractor instance for parsing the file
        """
        # Remove existing entities for this file
        self.remove_entities_for_file(graph, file_path)

        # Add new entities by parsing the file
        self.add_entities_for_file(graph, file_path, extractor)

    def remove_entities_for_file(self, graph: InMemoryGraph, file_path: str) -> None:
        """
        Remove all entities from a deleted file using transactional approach.

        Uses secondary indexes for O(removed × degree) complexity instead of O(F×R).
        Updates adjacency cache incrementally instead of full invalidation.

        NOTE on threading (BUG-02): This method acquires ``graph._lock`` (a
        reentrant ``RLock``) for the duration of its mutations so that the
        removal is atomic with respect to concurrent readers/writers. The
        public ``add_entity`` / ``add_relationship`` methods also acquire the
        same lock; the ``RLock`` allows ``add_entities_for_file`` to wrap its
        own mutation loop in ``with graph._lock:`` without deadlocking. Under
        the single-threaded patch orchestrator the lock is uncontended, but
        holding it keeps the ``GraphBackend`` thread-safe mutation contract
        consistent across all update paths.

        Args:
            graph: The InMemoryGraph to update
            file_path: Absolute path to the deleted file
        """
        with graph._lock:
            # Use _by_file index for O(k) lookup instead of O(N) scan
            entities_to_remove = list(graph._by_file.get(file_path, set()))
 
            # Collect all relationships to remove using _rels_by_endpoint index
            rel_ids_to_remove: set[str] = set()
            for eid in entities_to_remove:
                for rel in graph._rels_by_endpoint.get(eid, []):
                    if rel.id in graph._rel_ids:
                        rel_ids_to_remove.add(rel.id)
 
            # Build new relationships list (filtering out removed ones)
            relationships_to_keep = [r for r in graph.relationships if r.id not in rel_ids_to_remove]
 
            # Snapshot for rollback in case of partial mutation failure (BUG-03)
            original_entities = {eid: graph.entities[eid] for eid in entities_to_remove if eid in graph.entities}
            original_by_file = set(graph._by_file.get(file_path, set()))
            original_by_type = {
                ent.type: set(graph._by_type.get(ent.type, set()))
                for ent in original_entities.values()
            }
            original_relationships = list(graph.relationships)
            original_rel_ids = set(graph._rel_ids)
            original_rels_by_endpoint = {k: list(v) for k, v in graph._rels_by_endpoint.items()}
            original_stale_relations_count = graph._stale_relations_count
            original_adj_out = {k: list(v) for k, v in graph._adj_out.items()} if graph._adj_out is not None else None
            original_adj_in = {k: list(v) for k, v in graph._adj_in.items()} if graph._adj_in is not None else None

            # Apply all changes atomically
            try:
                # Remove entities and update secondary indexes
                for eid in entities_to_remove:
                    if eid in graph.entities:
                        entity = graph.entities[eid]
                        del graph.entities[eid]
                        # Update secondary indexes
                        graph._by_file[entity.file].discard(eid)
                        graph._by_type[entity.type].discard(eid)
 
                # Update relationships and purge every secondary endpoint
                # index entry (including counterparts outside the removed
                # file) plus the adjacency caches.
                graph.relationships = relationships_to_keep
                graph._rel_ids = {r.id for r in relationships_to_keep}
                removed_relationships = [
                    r for r in original_relationships
                    if r.id in rel_ids_to_remove
                ]
                graph._detach_relationship_ids(
                    rel_ids_to_remove, rels=removed_relationships
                )
                for eid in entities_to_remove:
                    graph._rels_by_endpoint.pop(eid, None)
 
                self.logger.debug(
                    "removed_entities_for_file",
                    file_path=file_path,
                    entity_count=len(entities_to_remove),
                    relationship_count=len(rel_ids_to_remove),
                )
 
            except Exception as e:
                # Rollback mutations to ensure transactional atomicity
                graph.entities.update(original_entities)
                graph._by_file[file_path] = original_by_file
                for etype, original_set in original_by_type.items():
                    graph._by_type[etype] = original_set
                graph.relationships = original_relationships
                graph._rel_ids = original_rel_ids
                graph._rels_by_endpoint = original_rels_by_endpoint
                graph._stale_relations_count = original_stale_relations_count
                graph._adj_out = original_adj_out
                graph._adj_in = original_adj_in

                if isinstance(e, (KeyError, ValueError, RuntimeError)):
                    self.logger.error(
                        "remove_entities_recoverable_error",
                        file_path=file_path,
                        error=str(e),
                        entities_targeted=len(entities_to_remove),
                        relationships_targeted=len(rel_ids_to_remove),
                    )
                    raise GraphConsistencyError(f"Failed to remove entities for {file_path}: {e}") from e
                else:
                    self.logger.exception("Unexpected error in remove_entities_for_file")
                    raise

    def add_entities_for_file(
        self,
        graph: InMemoryGraph,
        file_path: str,
        extractor: ASTExtractor,
    ) -> None:
        """
        Add entities for a new file.

        Parses the file and adds all entities and relationships to the graph.
        Handles parse errors gracefully by logging and skipping the file.

        NOTE on threading (BUG-02): File I/O and parsing happen *outside* the
        lock; only the graph mutation phase (the ``add_entity`` /
        ``add_relationship`` loop) is wrapped in ``with graph._lock:`` so the
        multi-entity add is atomic with respect to concurrent readers. The
        lock is a reentrant ``RLock``, so the inner ``add_entity`` /
        ``add_relationship`` calls (which also acquire it) do not deadlock.
        Combined with the locked ``remove_entities_for_file``, this makes
        each phase of ``update_entities_for_file`` individually atomic.

        Args:
            graph: The InMemoryGraph to update
            file_path: Absolute path to the new file
            extractor: ASTExtractor instance for parsing the file
        """
        from batho.modules.extraction.submodules.parser_factory.detector import default_detector
        from batho.modules.extraction.submodules.parser_factory.registry import get_extractor as _registry_get_extractor

        try:
            # Check if file exists and read content
            if not Path(file_path).exists():
                self.logger.warning("file_not_found", file_path=file_path)
                return

            content = read_file_bytes(
                file_path, max_size_kb=get_config_cached()["indexer"]["max_file_size_kb"], detect_binary=True
            )
            if content is None:
                self.logger.warning("file_read_failed", file_path=file_path)
                return

            # Determine extractor
            file_extractor: ASTExtractor | None = extractor
            if extractor is None:
                suffix = Path(file_path).suffix.lower()
                file_extractor = default_detector.get_extractor(
                    Path(file_path), content
                )
                if file_extractor is None:
                    file_extractor = _registry_get_extractor(suffix)

            if file_extractor is None:
                self.logger.warning("no_extractor_found", file_path=file_path)
                return

            # Parse file
            entities, relationships = file_extractor.parse_file(file_path, content)

            # Add to graph atomically (lock held only for the mutation phase;
            # file I/O and parsing already completed above without the lock).
            with graph._lock:
                for entity in entities:
                    graph.add_entity(entity)
                for rel in relationships:
                    graph.add_relationship(rel)

            self.logger.debug(
                "added_entities_for_file",
                file_path=file_path,
                entity_count=len(entities),
            )

        except Exception as exc:
            self.logger.warning(
                "file_parse_failed", file_path=file_path, error=str(exc)
            )

    def validate_graph_consistency(self, graph: "GraphBackend") -> bool:
        """
        Check for broken relationships after updates.

        Verifies that all relationship source and target IDs exist in the entities.
        Also checks for orphaned relationships and invalid entity references.

        Args:
            graph: The InMemoryGraph to validate

        Returns:
            True if graph is consistent, False otherwise
        """
        entity_ids = set(graph.entities.keys())
        broken_relationships = []

        def is_valid_target(target_id: str) -> bool:
            """Check if target is a valid entity reference or intentional external reference."""
            if target_id in entity_ids:
                return True
            # Allow UNRESOLVED and EXTERNAL_SYMBOL entity IDs
            target_entity = graph.entities.get(target_id)
            if target_entity is not None and target_entity.type in (EntityType.UNRESOLVED, EntityType.EXTERNAL_SYMBOL):
                return True
            # Allow special non-entity reference namespaces. ``batho``
            # project/external ids are NOT blanket-accepted: every persisted
            # ``batho`` endpoint must be materialized in the graph
            # (ARCH-GRAPH-001).
            valid_prefixes = ("external:", "file:", "anchor:", "import:", "resource:", "variable:", "image:")
            if any(target_id.startswith(prefix) for prefix in valid_prefixes):
                return True
            return False

        def is_valid_source(source_id: str) -> bool:
            """Check if source is a valid entity reference or file path (legacy behavior)."""
            if source_id in entity_ids:
                return True
            # Allow file paths as source (legacy behavior - some relationships use file path as source)
            if "/" in source_id or "\\" in source_id:
                return True
            return False

        for rel in graph.relationships:
            if not is_valid_source(rel.source_id) or not is_valid_target(rel.target_id):
                broken_relationships.append(rel)

        if broken_relationships:
            self.logger.warning(
                "graph_inconsistency_detected",
                broken_relationship_count=len(broken_relationships),
                total_relationships=len(graph.relationships),
            )
            return False

        # Check for unresolved entities in the graph
        # T13: count contextual stubs regardless of their entity type
        # (EXTERNAL_SYMBOL for new builds, UNRESOLVED for legacy artifacts).
        unresolved_entity_count = sum(
            1 for e in graph.entities.values() if e.is_contextual_stub
        )
        if unresolved_entity_count > 0:
            self.logger.debug("unresolved_entities_found", count=unresolved_entity_count)

        return True


