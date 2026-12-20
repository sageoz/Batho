"""
backend/context/codegraph.py — Production Code Graph Indexer.

Improvements over prototype:
- AST entity cache (flat-file msgpack, stores extracted entities, not just file state)
- AST entity caching: skips unchanged files entirely (no re-parsing)
- Parallel file extraction using multiprocessing (CPU-bound, bypasses GIL)
- Per-file exception isolation: one bad file never aborts the whole scan
- Binary file detection and size guard
- pathspec-based .gitignore support
- Synchronous (no async): cleaner for CLI and daemon usage

The InMemoryGraph is returned inline — no external persistence needed for
Batho's Markdown-based memory model.
"""

from __future__ import annotations

import os
import posixpath
import re
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

if TYPE_CHECKING:
    from batho.core.schemas import FileSnapshot
    from batho.modules.graph.builder.arrow_graph import ArrowGraph
    from batho.modules.graph.builder.protocol import GraphBackend

from batho.utils.ignore import walk_ignored_filtered
from batho.modules.graph.builder import reexports

import batho.utils.memory_monitor
from batho.core.config import get_active_root, get_config_cached
from batho.utils.file_io import read_file_bytes
from batho.utils.hash import compute_bytes_hash
from batho.utils.ignore import is_ignored, load_ignore_spec
from batho.utils.logging import get_logger
from batho.utils.memory_monitor import (
    cap_workers_by_ram,
    memory_monitor,
)

from batho.modules.storage.cache.unified_cache import (
    BathoCache,
    build_ast_cache_variant,
)
from batho.modules.extraction.extractor import ASTExtractor
from batho.modules.extraction.package_roots import (
    alias_candidates,
    build_module_suffix_index,
    derived_module_variants,
    manifest_roots_and_aliases,
    relative_import_candidates,
    reset_caches as reset_package_root_caches,
)
from batho.modules.extraction.pipeline import (
    extract_and_emit_parallel,
)
from batho.core.schemas import (
    Entity,
    EntityType,
    GraphConsistencyError,
    Relationship,
    RelationshipType,
    detect_package_from_config,
)
from batho.modules.extraction.scope_manager import ScopeManager, SymbolInfo

# Binary detection is now handled in batho.utils.file_io


# ---------------------------------------------------------------------------
# Ignore pattern support — re-export from centralized utility
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# InMemoryGraph
# ---------------------------------------------------------------------------


def _entity_affects_structure(entity: Entity) -> bool:
    """Whether an entity can change hierarchy/structure derived indexes."""
    if entity.type not in (EntityType.EXTERNAL_SYMBOL, EntityType.UNRESOLVED):
        return True
    return entity.is_contextual_stub


class InMemoryGraph:
    """
    In-memory graph of code entities and their relationships.

    Stores all entities and relationships extracted from the codebase AST.
    Uses lazy adjacency index building: the index is built on the first
    call to neighbors() and invalidated whenever a relationship is added.

    Secondary indexes (_by_file, _by_type, _rels_by_endpoint) provide O(k)
    lookups where k is the result size, instead of O(N) linear scans.
    """

    def __init__(
        self,
        entities: dict[str, Entity] | None = None,
        relationships: list[Relationship] | None = None,
    ) -> None:
        # RLock (reentrant) so public methods that already acquire _lock
        # (add_entity, add_relationship, ...) can be invoked safely from
        # within an outer `with self._lock:` critical section in callers
        # such as GraphUpdater.remove_entities_for_file /
        # add_entities_for_file. This keeps each multi-entity mutation
        # atomic without deadlocking.
        self._lock = threading.RLock()
        self.entities: dict[str, Entity] = entities if entities is not None else {}
        self.relationships: list[Relationship] = (
            relationships if relationships is not None else []
        )
        self._rel_ids: set[str] = {r.id for r in (relationships or [])}
        self._adj_out: dict[str, list[str]] | None = None
        self._adj_in: dict[str, list[str]] | None = None
        self._entity_structure_version = 0
        self._relationship_version = 0

        # Secondary indexes for O(k) lookups
        self._by_file: dict[str, set[str]] = defaultdict(set)
        self._by_type: dict[EntityType, set[str]] = defaultdict(set)
        self._rels_by_endpoint: dict[str, list[Relationship]] = defaultdict(list)
        self._stale_relations_count: int = 0

        # Build indexes from initial data
        if entities:
            for eid, entity in entities.items():
                self._by_file[entity.file].add(eid)
                self._by_type[entity.type].add(eid)
        if relationships:
            for rel in relationships:
                self._rels_by_endpoint[rel.source_id].append(rel)
                self._rels_by_endpoint[rel.target_id].append(rel)

    def _put_entity_locked(self, entity_id: str, entity: Entity) -> None:
        """Store an entity under entity_id, maintaining file/type indexes."""
        old = self.entities.get(entity_id)
        if old is not None:
            if old.file != entity.file:
                self._by_file[old.file].discard(entity_id)
            if old.type != entity.type:
                self._by_type[old.type].discard(entity_id)
        self.entities[entity_id] = entity
        self._by_file[entity.file].add(entity_id)
        self._by_type[entity.type].add(entity_id)
        if (old is not None and _entity_affects_structure(old)) or _entity_affects_structure(entity):
            self._entity_structure_version += 1

    def _detach_relationship_ids(
        self,
        rel_ids: set[str] | list[str] | tuple[str, ...],
        *,
        rels: list[Relationship] | None = None,
    ) -> None:
        """Remove relationships from canonical state and every secondary index.

        Removes all occurrences from every counterpart endpoint list (self
        loops are indexed twice), drops empty endpoint keys, and invalidates
        adjacency caches instead of leaving tombstoned entries behind.
        """
        if not rel_ids:
            return
        rel_id_set = set(rel_ids)
        removed = [r for r in self.relationships if r.id in rel_id_set]
        if removed:
            self.relationships = [
                r for r in self.relationships if r.id not in rel_id_set
            ]
            self._rel_ids.difference_update(rel_id_set)
            self._relationship_version += 1
        all_rels = list(rels or ()) + removed
        affected = {
            endpoint
            for rel in all_rels
            for endpoint in (rel.source_id, rel.target_id)
        }
        for endpoint in affected:
            lst = self._rels_by_endpoint.get(endpoint)
            if not lst:
                continue
            kept = [r for r in lst if r.id not in rel_id_set]
            if kept:
                self._rels_by_endpoint[endpoint] = kept
            else:
                self._rels_by_endpoint.pop(endpoint, None)
        self._adj_out = None
        self._adj_in = None
        self._stale_relations_count = 0

    def add_entity(self, entity: Entity) -> None:
        with self._lock:
            self._put_entity_locked(entity.id, entity)

    def add_relationship(self, relationship: Relationship) -> None:
        with self._lock:
            if relationship.id in self._rel_ids:
                return
            self._rel_ids.add(relationship.id)
            self.relationships.append(relationship)
            self._relationship_version += 1

            # Update secondary index
            self._rels_by_endpoint[relationship.source_id].append(relationship)
            self._rels_by_endpoint[relationship.target_id].append(relationship)

            # Incremental update instead of full invalidation
            if self._adj_out is not None:
                self._adj_out.setdefault(relationship.source_id, []).append(relationship.target_id)
            if self._adj_in is not None:
                self._adj_in.setdefault(relationship.target_id, []).append(relationship.source_id)

    def add_entities_batch(self, entities: list[Entity]) -> None:
        """Add multiple entities efficiently in a single operation."""
        with self._lock:
            for entity in entities:
                self._put_entity_locked(entity.id, entity)

    def add_relationships_batch(self, relationships: list[Relationship]) -> None:
        """Add multiple relationships efficiently in a single operation."""
        with self._lock:
            for relationship in relationships:
                if relationship.id in self._rel_ids:
                    continue
                self._rel_ids.add(relationship.id)
                self.relationships.append(relationship)
                self._relationship_version += 1

                # Update secondary index
                self._rels_by_endpoint[relationship.source_id].append(relationship)
                self._rels_by_endpoint[relationship.target_id].append(relationship)

                # Incremental update instead of full invalidation
                if self._adj_out is not None:
                    self._adj_out.setdefault(relationship.source_id, []).append(relationship.target_id)
                if self._adj_in is not None:
                    self._adj_in.setdefault(relationship.target_id, []).append(relationship.source_id)

    def get_entity(self, entity_id: str) -> Entity | None:
        return self.entities.get(entity_id)

    @property
    def entity_structure_version(self) -> int:
        return self._entity_structure_version

    @property
    def relationship_version(self) -> int:
        return self._relationship_version

    def _build_index(self) -> None:
        out: dict[str, list[str]] = {}
        in_: dict[str, list[str]] = {}
        for rel in self.relationships:
            out.setdefault(rel.source_id, []).append(rel.target_id)
            in_.setdefault(rel.target_id, []).append(rel.source_id)
        self._adj_out = out
        self._adj_in = in_

    def _ensure_adjacency(self) -> None:
        if self._adj_out is None or self._adj_in is None:
            self._build_index()

    def neighbors(self, entity_id: str, direction: str = "out") -> list[str]:
        if self._adj_out is None:
            self._build_index()
        if direction == "out":
            return list(self._adj_out.get(entity_id, []))  # type: ignore[union-attr]
        if direction == "in":
            return list(self._adj_in.get(entity_id, []))  # type: ignore[union-attr]
        out = self._adj_out.get(entity_id, [])  # type: ignore[union-attr]
        in_ = self._adj_in.get(entity_id, [])  # type: ignore[union-attr]
        return list(dict.fromkeys(out + in_))

    def has_incoming_edges(self, entity_id: str) -> bool:
        self._ensure_adjacency()
        return bool(self._adj_in.get(entity_id, []))  # type: ignore[union-attr]

    def has_outgoing_edges(self, entity_id: str) -> bool:
        self._ensure_adjacency()
        return bool(self._adj_out.get(entity_id, []))  # type: ignore[union-attr]

    def get_all_nodes(self) -> list[str]:
        return list(self.entities.keys())

    def entities_by_file(self, file_path: str) -> list[Entity]:
        """Return entities for a file path using secondary index (O(k))."""
        with self._lock:
            return [
                self.entities[eid]
                for eid in sorted(self._by_file.get(file_path, set()))
                if eid in self.entities
            ]

    def entities_by_type(self, entity_type: EntityType) -> list[Entity]:
        """Return entities of a specific type using secondary index (O(k))."""
        with self._lock:
            return [
                self.entities[eid]
                for eid in sorted(self._by_type.get(entity_type, set()))
                if eid in self.entities
            ]

    def get_rels_by_endpoint(self, entity_id: str) -> list[Relationship]:
        """Return all relationships where entity_id is source or target (O(k))."""
        return list(self._rels_by_endpoint.get(entity_id, []))

    def degree_by_endpoint(self, entity_id: str) -> int:
        """Count relationships touching entity_id (O(1), matches len of endpoint list)."""
        return len(self._rels_by_endpoint.get(entity_id, ()))

    def entity_ids_by_type(self, entity_type: EntityType) -> list[str]:
        """Return entity ids of a type without materializing entities (O(k))."""
        with self._lock:
            return [
                eid
                for eid in sorted(self._by_type.get(entity_type, set()))
                if eid in self.entities
            ]

    def update_entity(self, entity_id: str, entity: Entity) -> None:
        """Insert or replace an entity, keeping secondary indexes consistent.

        Handles file/type changes by discarding stale index entries before
        re-adding under the new file/type.
        """
        with self._lock:
            self._put_entity_locked(entity_id, entity)

    def update_relationships(self, relationships: list[Relationship]) -> None:
        """Replace the full relationship list and rebuild dependent indexes."""
        with self._lock:
            self.relationships = list(relationships)
            self._rel_ids = {r.id for r in self.relationships}
            self._relationship_version += 1
            self._adj_out = None
            self._adj_in = None
            self._rels_by_endpoint.clear()
            for rel in self.relationships:
                self._rels_by_endpoint[rel.source_id].append(rel)
                self._rels_by_endpoint[rel.target_id].append(rel)
            self._stale_relations_count = 0

    def update_relationship(self, relationship: Relationship) -> None:
        """Replace a single relationship (matched by id); add if missing."""
        with self._lock:
            idx = next(
                (i for i, r in enumerate(self.relationships) if r.id == relationship.id),
                None,
            )
            if idx is None:
                if relationship.id in self._rel_ids:
                    return
                self._rel_ids.add(relationship.id)
                self.relationships.append(relationship)
                self._relationship_version += 1
                self._rels_by_endpoint[relationship.source_id].append(relationship)
                self._rels_by_endpoint[relationship.target_id].append(relationship)
                if self._adj_out is not None:
                    self._adj_out.setdefault(relationship.source_id, []).append(relationship.target_id)
                if self._adj_in is not None:
                    self._adj_in.setdefault(relationship.target_id, []).append(relationship.source_id)
                return

            old = self.relationships[idx]
            self.relationships[idx] = relationship
            self._relationship_version += 1
            old_id = old.id
            endpoints = {
                old.source_id,
                old.target_id,
                relationship.source_id,
                relationship.target_id,
            }
            for endpoint in endpoints:
                lst = self._rels_by_endpoint.get(endpoint)
                if not lst:
                    continue
                kept = [r for r in lst if r.id != old_id]
                if kept:
                    self._rels_by_endpoint[endpoint] = kept
                else:
                    self._rels_by_endpoint.pop(endpoint, None)
            self._rels_by_endpoint[relationship.source_id].append(relationship)
            self._rels_by_endpoint[relationship.target_id].append(relationship)
            self._adj_out = None
            self._adj_in = None

    def compact(self) -> None:
        """No-op lifecycle hook for GraphBackend parity (ArrowGraph compacts)."""

    def close(self) -> None:
        """No-op lifecycle hook for GraphBackend parity (ArrowGraph frees mmap)."""

    def _remove_entity_indexes(self, entity_id: str) -> None:
        """Remove an entity from secondary indexes."""
        entity = self.entities.get(entity_id)
        if entity:
            self._by_file[entity.file].discard(entity_id)
            self._by_type[entity.type].discard(entity_id)

    def remove_node(self, entity_id: str) -> bool:
        with self._lock:
            entity = self.entities.get(entity_id)
            if entity is None:
                return False

            del self.entities[entity_id]
            if _entity_affects_structure(entity):
                self._entity_structure_version += 1
            self._by_file[entity.file].discard(entity_id)
            self._by_type[entity.type].discard(entity_id)

            rels = list(self._rels_by_endpoint.get(entity_id, []))
            rel_ids = {rel.id for rel in rels}
            if rel_ids:
                self._detach_relationship_ids(rel_ids, rels=rels)
            self._rels_by_endpoint.pop(entity_id, None)
            return True

    def evict_file_graph(self, file_path: str) -> None:
        """Safely evicts file entities and relationships without corrupting secondary indexes."""
        with self._lock:
            entities_to_remove = sorted(self._by_file.get(file_path, set()))
            if not entities_to_remove:
                return

            rels_to_remove: dict[str, Relationship] = {}
            for eid in entities_to_remove:
                ent = self.entities.pop(eid, None)
                if ent:
                    if _entity_affects_structure(ent):
                        self._entity_structure_version += 1
                    self._by_type[ent.type].discard(eid)
                for rel in self._rels_by_endpoint.get(eid, []):
                    rels_to_remove[rel.id] = rel

            self._by_file.pop(file_path, None)
            if rels_to_remove:
                self._detach_relationship_ids(
                    set(rels_to_remove), rels=list(rels_to_remove.values())
                )
            for eid in entities_to_remove:
                self._rels_by_endpoint.pop(eid, None)
            self._stale_relations_count = 0

    def root_entities(self) -> list[Entity]:
        return [e for e in self.entities.values() if e.parent_id is None]

    def to_dict(self, *, view: str = "storage") -> dict[str, Any]:
        return {
            "entities": [e.to_dict(view=view) for e in self.entities.values()],
            "entities_by_id": {
                eid: e.to_dict(view=view) for eid, e in self.entities.items()
            },
            "relationships": [r.to_dict() for r in self.relationships],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InMemoryGraph":
        graph = cls()
        for e_data in data.get("entities_by_id", {}).values():
            graph.add_entity(Entity.from_dict(e_data))
        for r_data in data.get("relationships", []):
            graph.add_relationship(Relationship.from_dict(r_data))
        return graph

    def stats(self) -> dict[str, Any]:
        """Get statistics about the graph for profiling and monitoring."""
        files: set[str] = set()
        entity_types: dict[str, int] = {}
        for entity in self.entities.values():
            files.add(entity.file)
            entity_types[entity.type.value] = entity_types.get(entity.type.value, 0) + 1

        relationship_types: dict[str, int] = {}
        for rel in self.relationships:
            relationship_types[rel.type.value] = relationship_types.get(rel.type.value, 0) + 1

        return {
            "entity_count": len(self.entities),
            "relationship_count": len(self.relationships),
            "file_count": len(files),
            "entity_types": entity_types,
            "total_entities": len(self.entities),
            "total_relationships": len(self.relationships),
            "relationship_types": relationship_types,
            "files_indexed": len(self._by_file),
            "indexes_valid": self._adj_out is not None,
        }

    def enrich_from_storage_view(self, storage_view_data: dict[str, Any]) -> None:
        """Enrich graph entities with raw_content and raw_bytes from storage view."""
        if not storage_view_data:
            return
        with self._lock:
            for file_entry in storage_view_data.get("files", []):
                for entity_data in file_entry.get("entities", []):
                    entity_id = entity_data.get("id")
                    if entity_id and entity_id in self.entities:
                        entity = self.entities[entity_id]
                        updates: dict[str, Any] = {}
                        if "raw_content" in entity_data:
                            updates["raw_content"] = entity_data["raw_content"]
                        if "raw_bytes" in entity_data:
                            raw_bytes_val = entity_data["raw_bytes"]
                            if isinstance(raw_bytes_val, str) and raw_bytes_val:
                                updates["raw_bytes"] = bytes.fromhex(raw_bytes_val)
                            elif raw_bytes_val:
                                updates["raw_bytes"] = raw_bytes_val
                        if updates:
                            self.entities[entity_id] = entity.model_copy(
                                update=updates
                            )


    def __len__(self) -> int:
        return len(self.entities)

    def __contains__(self, entity_id: str) -> bool:
        return entity_id in self.entities

    def __repr__(self) -> str:
        return f"InMemoryGraph(entities={len(self.entities)}, relationships={len(self.relationships)})"


# ---------------------------------------------------------------------------
# IncrementalGraphUpdater
# ---------------------------------------------------------------------------


class IncrementalGraphUpdater:
    """
    Handles incremental updates to the InMemoryGraph for modified files.

    Provides methods to update entities for changed files without full rebuild.
    Maintains graph consistency and handles edge cases like missing files and parse errors.
    """

    def __init__(self) -> None:
        self.logger = get_logger(__name__, operation="incremental_updater")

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


# ---------------------------------------------------------------------------
# CodeGraphIndexer
# ---------------------------------------------------------------------------


def merge_external_scope(target: ScopeManager, source: ScopeManager) -> None:
    """Bulk-merge all global symbols from source into target (write-once, no lock per symbol)."""
    target.merge_global_symbols_from(source)


# Common stdlib module names across supported languages (Python, Go, Rust, C++).
# Used by the stdlib-prefix fast-path in resolve_contextual_stubs to quickly
# resolve stubs that reference well-known standard library modules.
_STDLIB_MODULE_PREFIXES = frozenset({
    # Python
    "std", "os", "re", "sys", "json", "math", "time",
    "fmt", "io", "net", "sync", "strings", "context",
    "collections", "pathlib", "datetime", "threading",
    "subprocess", "logging", "typing", "itertools",
    "functools", "abc", "copy", "hashlib", "pickle",
    "sqlite3", "csv", "xml", "html", "urllib",
    # Node.js / JavaScript / TypeScript
    "fs", "path", "http", "https", "crypto", "stream",
    "events", "util", "process", "console", "buffer",
    "url", "querystring", "tls", "dgram", "dns",
    "cluster", "readline", "repl", "vm", "zlib", "assert",
    "timers", "worker_threads", "child_process",
})


# ---------------------------------------------------------------------------
# Phase 4: Confidence scoring — resolution strategy tiers
# ---------------------------------------------------------------------------

# Confidence scores for each resolution strategy (codebase-indexer-py pattern).
# Tagged on every resolved stub so downstream consumers (queries, visualizations,
# exports) can filter by confidence level.
_RESOLUTION_CONFIDENCE: dict[str, float] = {
    "exact_match": 0.95,        # Tier 1: Direct dotpath lookup
    "stdlib_method": 0.90,      # Tier 2: Stdlib method / module prefix match
    "package_alias": 0.85,      # Tier 3b: Derived import-namespace alignment (T11)
    "external_prefix": 0.55,    # Tier 3c: unverified external-prefix member synthesis
    "parent_chain": 0.75,       # Tier 4: Parent stub chain building
    "sibling_module": 0.75,     # Tier 4b: Sibling-stub module join (split attribute refs)
    "relative_path": 0.85,      # T12: importer-relative file specifier ('./', '../', '/');
                                # T33: Python dotted-relative import ('.writer', '..models')
    "scope_qualified": 0.70,    # Tier 5: Caller-scope qualified path
    "receiver_param": 0.90,     # T1: receiver type from annotated parameter (`svc: GraphService`)
    "receiver_alias": 0.90,     # Receiver-typing layer: import alias from stub metadata (`pa = pyarrow`)
    "receiver_assignment": 0.75,  # T1: receiver type from assignment/DI-default flow (`svc = get_svc()`)
    "receiver_type": 0.65,      # Tier 6: Receiver-type inference (hints, self, static)
    "enclosing_class_method": 0.85,  # T34: intra-class `self.<name>` member on the
                                     # enclosing class (then its INHERITS chain)
    "module_attribute_bounded": 0.70,  # T34: module-bounded constant read — the dotted
                                       # chain resolves to a first-party module and the
                                       # trailing attribute has no symbol-level entity
    "ambiguous": 0.50,          # Tier 6.5: Multiple equally-plausible candidates
    "unresolved": 0.0,          # Tier 7: No match
}


# ---------------------------------------------------------------------------
# T1: Receiver-type inference helpers
# ---------------------------------------------------------------------------

# Entity types a receiver variable's type can resolve to for member lookup.
_TYPE_LIKE_ENTITY_TYPES = frozenset({
    EntityType.CLASS, EntityType.STRUCT, EntityType.TRAIT,
    EntityType.INTERFACE, EntityType.ENUM, EntityType.TYPE_ALIAS,
})
# Entity types that can be the target of a `var.method()` call.

_CALLABLE_MEMBER_TYPES = frozenset({
    EntityType.FUNCTION, EntityType.METHOD,
    EntityType.CONSTRUCTOR, EntityType.PROPERTY,
})

# T33: entity types a Python relative-import member (`from .writer import f`,
# `from ..models import RepairResult`) may resolve to — the importing symbol
# is a function, a type, or a class-level callable; module-level constants
# are never extracted (T34), so they are deliberately absent.
_RELATIVE_MEMBER_TYPES = _CALLABLE_MEMBER_TYPES | _TYPE_LIKE_ENTITY_TYPES

# T33: shape of a Python dotted-relative import target captured into
# stub.target_name — leading dots, then identifier segments (`..models.X`).
_PY_RELATIVE_IMPORT_RE = re.compile(r"\.+[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\Z")

# One identifier segment (module/attribute/member name).
_PY_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*\Z")

# T34: cap on the INHERITS-chain (MRO) walk depth — pathological base chains
# (or cycles, which are separately guarded) must not turn resolution into an
# unbounded traversal.
_MRO_MAX_DEPTH = 8

# T34: relationship types eligible for module-bounded resolution — reads and
# imports only (a call or write to a module-constant chain is not a
# module-attribute read).
_BOUNDED_REL_TYPES = frozenset({RelationshipType.READS, RelationshipType.IMPORTS})

# Generic/container names in annotations. Three flavors:
# - _TYPE_CONTAINER_NAMES: the receiver IS the container — `users: list[User]`
#   runs list methods (`users.add` is a list op, never `User.add`), and
#   `opt.unwrap` is `Option.unwrap`. `_pick_type_ident` returns the wrapper.
# - _TYPE_WRAPPER_NAMES (transparent): the meaningful type is the inner
#   identifier — `Optional[GraphService]` → `GraphService`,
#   `type[Foo]` → `Foo`, `Box<User>` → `User` (auto-deref).
# - _TYPE_NON_TYPE_NAMES: annotation positions carrying no resolvable type
#   (`-> None`, primitives) — skipped so they yield nothing instead of a
#   bogus "None"/"int" receiver type.
_TYPE_CONTAINER_NAMES = frozenset({
    "list", "dict", "set", "tuple", "frozenset",
    "List", "Dict", "Tuple", "Set", "FrozenSet",
    "Sequence", "Mapping", "MutableMapping", "Iterable", "Iterator",
    "Callable", "Awaitable", "Coroutine",
    "Promise", "Array", "ReadonlyArray", "Record",
    "Vec", "HashMap", "HashSet", "Option", "Result", "Maybe",
    "Literal",
})

_TYPE_WRAPPER_NAMES = frozenset({
    "Optional", "Union", "Annotated", "Type", "type",
    "Partial", "Required", "NotRequired", "ClassVar", "Final",
    "Box",
})

_TYPE_NON_TYPE_NAMES = frozenset({
    "None", "NoneType", "null", "undefined", "void", "Any",
    "unknown", "never", "Self",
    # primitives — `x: int`/`-> str` carry no project/std member type
    "int", "str", "float", "bool", "bytes", "complex",
    "string", "number", "boolean", "object", "symbol", "bigint",
    "char", "i8", "i16", "i32", "i64", "i128",
    "u8", "u16", "u32", "u64", "u128", "usize", "isize",
    "f16", "f32", "f64",
})

_TYPE_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
_MEMBER_NAME_SUFFIX_RE_TEMPLATE = r"(?:_\[[0-9a-fA-F]+\])?\Z"


def _pick_type_ident(text: str | None) -> str | None:
    """Most plausible type name inside an annotation/expression string.

    A container generic returns the container itself — ``list[User]`` types
    the receiver as ``list`` so ``users.add`` can't fabricate a
    ``User.add`` edge. Transparent wrappers unwrap — ``Optional[GraphService]``
    → ``GraphService``. Non-type names (``None``, primitives) yield nothing.
    Prefers the first candidate starting uppercase; falls back to the first.
    """
    if not text:
        return None
    idents = _TYPE_IDENT_RE.findall(text)
    candidates: list[str] = []
    for ident in idents:
        if ident in _TYPE_CONTAINER_NAMES:
            return ident
        if ident in _TYPE_WRAPPER_NAMES or ident in _TYPE_NON_TYPE_NAMES:
            continue
        candidates.append(ident)
    for ident in candidates:
        if ident[:1].isupper():
            return ident
    return candidates[0] if candidates else None


def _single_call_arg_ident(text: str, arg_start: int) -> str | None:
    """Inner ident of a wrapper call's sole call/ident argument.

    ``arg_start`` is the offset just past the outer call's ``(``. Returns the
    callee for ``Depends(get_svc())``, the bare ident for
    ``Depends(get_svc)``, and None for empty/multi-arg/non-ident argument
    lists — mirroring the extractor's ``assigned_inner`` capture (DI
    wrappers like ``Depends(f)`` where the inner reference is the real
    type producer).
    """
    depth = 1
    i = arg_start
    while i < len(text) and depth:
        c = text[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    if depth:
        return None
    arg = text[arg_start:i].strip()
    m = re.match(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", arg)
    if not m:
        return None
    rest = arg[m.end():].lstrip()
    if not rest:
        return m.group(0)
    if rest.startswith("("):
        # Sole argument is itself a call — accept any balanced arg list.
        d = 0
        for j, ch in enumerate(rest):
            if ch == "(":
                d += 1
            elif ch == ")":
                d -= 1
                if d == 0:
                    return m.group(0) if not rest[j + 1:].strip() else None
        return None
    return None


def _signature_param_map(signature: str) -> dict[str, tuple[str | None, str | None]]:
    """Parse ``name: ann = default`` parameters out of a stored signature.

    Returns ``{param_name: (annotation_text, default_text)}``. Language-agnostic:
    works for Python/TS/Go-style ``(``…``)`` signatures; ignores ``self``/``cls``/
    ``this`` and non-identifier params (``*args`` handled via the ``\\*+`` prefix).
    """
    out: dict[str, tuple[str | None, str | None]] = {}
    if not signature:
        return out
    lpar = signature.find("(")
    if lpar < 0:
        return out
    depth = 0
    rpar = -1
    in_default = False
    for i in range(lpar, len(signature)):
        c = signature[i]
        if c in "([{" or (c == "<" and not in_default):
            depth += 1
        elif c in ")]}" or (c == ">" and not in_default):
            depth -= 1
            if depth == 0:
                rpar = i
                break
        elif c == "=" and depth == 1:
            # Entering a default value — `<`/`>` there are comparisons
            # (`x > y`), not generics; stop angle-bracket depth counting.
            in_default = True
        elif c == "," and depth == 1:
            in_default = False
    if rpar < 0:
        return out
    params_text = signature[lpar + 1:rpar]

    # Split on top-level commas (respecting nested brackets). Same rule as
    # the rpar scan: `<`/`>` count only outside `= …` default regions.
    parts: list[str] = []
    depth = 0
    in_default = False
    cur: list[str] = []
    for c in params_text:
        if c in "([{" or (c == "<" and not in_default):
            depth += 1
        elif c in ")]}" or (c == ">" and not in_default):
            depth -= 1
        if c == "," and depth == 0:
            in_default = False
            parts.append("".join(cur))
            cur = []
        else:
            if c == "=" and depth == 0:
                in_default = True
            cur.append(c)
    if cur:
        parts.append("".join(cur))

    for raw in parts:
        p = raw.strip()
        if not p or p in ("self", "cls", "this"):
            continue
        m = re.match(r"^\*+\s*([A-Za-z_]\w*)\s*(.*)$", p, re.S) or re.match(
            r"^([A-Za-z_]\w*)\s*(.*)$", p, re.S
        )
        if not m:
            continue
        name, rest = m.group(1), m.group(2).strip()
        ann: str | None = None
        default: str | None = None
        if rest.startswith(":"):
            ann_buf = rest[1:]
            d = 0
            cut = len(ann_buf)
            for i, c in enumerate(ann_buf):
                if c in "([{<":
                    d += 1
                elif c in ")]}>":
                    d -= 1
                elif c == "=" and d == 0:
                    cut = i
                    break
            ann = ann_buf[:cut].strip() or None
            if cut < len(ann_buf):
                default = ann_buf[cut + 1:].strip() or None
        elif rest.startswith("="):
            default = rest[1:].strip() or None
        out[name] = (ann, default)
    return out


def _return_type_name(signature: str | None) -> str | None:
    """Return-type name from a stored signature.

    Handles Python/C++ style ``-> T`` plus the TS/TSX builder's shape where
    the captured ``type_annotation`` node retains its colon: ``-> : T``.
    """
    if not signature:
        return None
    m = re.search(r"->\s*:?\s*([A-Za-z_][\w.\[\]|,<> ]*)", signature)
    if not m:
        m = re.search(r"\)\s*:\s*([A-Za-z_][\w.\[\]<>]*)", signature)
    if not m:
        return None
    return _pick_type_ident(m.group(1))


def _member_name_matches(entity_name: str, expected: str) -> bool:
    """``GraphService.get_entity_[800748]`` matches expected ``GraphService.get_entity``."""
    return re.fullmatch(
        re.escape(expected) + _MEMBER_NAME_SUFFIX_RE_TEMPLATE,
        entity_name or "",
    ) is not None


def _external_qualified_name(entity_id: str) -> Optional[str]:
    """Dotted qualified name inside a packaged-symbol entity id.

    ``batho pip fastapi >=0.141.1 fastapi/FastAPI().`` → ``fastapi.FastAPI``;
    module ids ``… fastapi/`` → ``fastapi``. Returns None for non-packaged
    ids (project entities, stdlib, unresolved stubs).
    """
    # The trailing path field can never contain a space, but the version
    # spec can (PEP 508 allows `>= 0.100, < 1.0`) — anchor the tail on the
    # LAST space and parse the head fields left-to-right so spaced specs
    # don't misalign the derived name.
    head, _, tail = entity_id.rpartition(" ")
    parts = head.split(" ")
    if len(parts) < 4 or parts[0] != "batho" or not tail:
        return None
    tail = tail.strip().rstrip(".#")
    if tail.endswith("()"):
        tail = tail[:-2]
    tail = tail.rstrip("/")
    return tail.replace("/", ".") or None


# Doc→module rationale-link derivation caps (T5): at most this many module
# targets per document, and docs larger than this are not read for mention
# tokens.
_DOC_LINK_MAX_TARGETS = 5
_DOC_LINK_MAX_BYTES = 1_000_000


# ---------------------------------------------------------------------------
# Phase 4: Conservative pruning — common stdlib method names
# ---------------------------------------------------------------------------

# Common method names that are safe to prune if receiver type is unknown.
# These are stdlib methods that appear on many types — resolving them to a
# specific type is not meaningful, and leaving them as unresolved stubs
# clutters the graph with false "gaps."
_PRUNABLE_METHOD_NAMES: frozenset[str] = frozenset({
    # Rust — Option/Result/Iterator/Vec/String/convert methods
    "unwrap", "unwrap_or", "unwrap_or_else", "expect", "clone", "into", "as_ref",
    "as_mut", "to_owned", "to_string", "map", "map_err", "and_then", "or", "ok",
    "err", "is_some", "is_none", "is_ok", "is_err", "iter", "into_iter", "next",
    "collect", "filter", "fold", "for_each", "enumerate", "zip", "len", "is_empty",
    "get", "push", "pop", "insert", "remove", "contains", "clear", "extend",
    "copied", "cloned", "take", "skip", "rev", "chain", "flat_map", "filter_map",
    "any", "all", "count", "sum", "min", "max", "peekable", "dedup",
    # JavaScript — Array/String/Promise methods
    "then", "catch", "finally", "reduce", "forEach", "slice", "splice", "concat",
    "join", "split", "replace", "trim", "includes", "indexOf", "find", "findIndex",
    "some", "every", "flat", "flatMap", "sort", "reverse", "fill", "keys", "values",
    "entries", "charAt", "charCodeAt", "substring", "toLowerCase", "toUpperCase",
    "padStart", "padEnd", "repeat", "startsWith", "endsWith", "normalize",
    # Python — list/dict/set/str methods
    "append", "copy", "index", "items", "update",
    "setdefault", "popitem", "fromkeys", "add", "discard", "union", "intersection",
    "difference", "symmetric_difference", "issubset", "issuperset", "format",
    "encode", "decode", "strip", "lstrip", "rstrip", "partition", "rpartition",
    "rsplit", "splitlines", "swapcase", "title", "zfill", "isalpha", "isdigit",
    "isalnum", "isupper", "islower", "isspace",
})


def _relative_path_key(file_path: Path, fallback: str, root_path: Path) -> str:
    try:
        return file_path.relative_to(root_path).as_posix()
    except ValueError:
        try:
            return file_path.resolve().relative_to(root_path).as_posix()
        except (ValueError, OSError):
            return fallback.replace("\\", "/")


def _ensure_external_endpoint(
    graph: "InMemoryGraph | ArrowGraph",
    info: Any,
    name: str | None = None,
) -> "Entity | None":
    """Materialize a single external endpoint exactly once.

    Every resolved external target must have an entity so persisted edges
    never dangle. Heuristic prefix-synthesis hits carry distinct provenance
    (``is_heuristic`` / ``external_unverified``) so they are never
    indistinguishable from verified export-table hits (ARCH-GRAPH-001).
    """
    symbol_id = getattr(info, "symbol_id", "") or ""
    if not symbol_id:
        return None
    existing = graph.get_entity(symbol_id)
    if existing is not None:
        return existing
    heuristic = bool(getattr(info, "is_heuristic", False))
    metadata: dict[str, Any] = {
        "is_hollow": True,
        "is_external": True,
        "symbol_type": getattr(info, "symbol_type", "external") or "external",
        "scope_path": getattr(info, "scope_path", ""),
    }
    if heuristic:
        metadata["is_heuristic"] = True
        metadata["external_unverified"] = True
    ent = Entity.model_construct(
        id_override=symbol_id,
        name=name or symbol_id,
        type=EntityType.EXTERNAL_SYMBOL,
        file="",
        start_line=1,
        end_line=1,
        start_byte=0,
        end_byte=0,
        parent_id=None,
        raw_content=None,
        raw_bytes=None,
        metadata=metadata,
    )
    graph.add_entity(ent)
    return ent


def _register_synthesized_external(
    graph: "InMemoryGraph | ArrowGraph",
    scope_manager: ScopeManager,
    info: Any,
    name: str,
) -> None:
    """Shared registration+materialization for heuristic external synthesis.

    Used by both the resolution boundary (external_prefix) and the receiver
    member-synthesis branch so neither path can diverge on provenance or
    endpoint materialization.
    """
    heuristic = bool(getattr(info, "is_heuristic", False))
    if hasattr(scope_manager, "add_external_symbol"):
        scope_manager.add_external_symbol(
            name,
            info.symbol_id,
            "external",
            is_heuristic=heuristic,
        )
    _ensure_external_endpoint(graph, info, name=name)


def _materialize_external_symbols(graph: "InMemoryGraph | ArrowGraph", scope_manager: ScopeManager) -> int:
    """Create EXTERNAL_SYMBOL entities in the graph for all external symbols in the scope manager.
    
    Returns the number of external symbol entities created.
    """
    from batho.core.schemas import Entity, EntityType
    
    global_symbols = scope_manager.get_global_symbols()
    created = 0

    external_entries: list[tuple[str, str, str, dict[str, Any]]] = []
    for partition in sorted(global_symbols):
        symbols_map = global_symbols[partition]
        for name in sorted(symbols_map):
            info = symbols_map[name]
            if not info.get("is_external", False):
                continue
            external_entries.append((info["symbol_id"], name, partition, info))
    external_entries.sort(key=lambda item: (item[0], item[1], item[2]))

    for symbol_id, name, _partition, info in external_entries:
        # Skip if entity already exists in graph
        if symbol_id in graph.entities:
            continue
        heuristic = bool(info.get("is_heuristic", False))
        ent = Entity.model_construct(
            id_override=symbol_id,
            name=name,
            type=EntityType.EXTERNAL_SYMBOL,
            file="",
            start_line=1,
            end_line=1,
            start_byte=0,
            end_byte=0,
            parent_id=None,
            raw_content=None,
            raw_bytes=None,
            metadata={
                "is_hollow": True,
                "is_external": True,
                "symbol_type": info.get("symbol_type", "external"),
                "scope_path": info.get("scope_path", ""),
                "is_heuristic": heuristic,
                "external_unverified": heuristic,
            },
        )
        graph.add_entity(ent)
        created += 1

    return created

class CodeGraphIndexer:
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

        # cache_path should be derived from config: get_config_cached()["paths"]["db_path"]
        # max_workers should be derived from config: get_config_cached()["indexer"]["max_workers"]
        # max_file_size_kb should be derived from config: get_config_cached()["indexer"]["max_file_size_kb"]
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
        self.logger = get_logger(__name__, operation="index")
        root_path = Path(root).resolve() if root else None
        self._cache = BathoCache(
            cache_path=cache_path,
            repo_root=root_path,
            ast_cache_dir=ast_cache_dir,
        )
        self._root: Path | None = root_path
        self.build_stats: dict[str, Any] = {}  # populated after build_graph(); distinct from stats() method
        self._last_reconstruction: Any = None  # set after reconstruct_file
        self._unindexed_files: list[tuple[str, str]] = []  # (abs_path_str, rel_path_str) populated by build_graph()
        self._indexed_files: list[str] = []
        self._keep_nodes: set[str] = set()
        # Stub-resolution rewrites accumulated across resolve_contextual_stubs
        # passes: stub_id -> (resolved_target_id, confidence, metadata_merge).
        # Consumed by the orchestrator to persist resolved targets into
        # rels_views (worker blobs carry pre-resolution "unresolved:" targets).
        self.stub_resolutions: dict[str, tuple[str, float, dict[str, Any]]] = {}
        # Stub-entity metadata merges: stub_id -> {stub_resolution_state,
        # resolved_target_id, resolution_strategy, resolution_confidence,
        # prune_reason}. Persisted onto agent_views stub rows at writer
        # finalize so artifact consumers can distinguish resolved / pruned /
        # unresolved stubs (T5 entity-row contract).
        self.stub_entity_meta: dict[str, dict[str, Any]] = {}
        # T34: strategy provenance stashed by resolution tiers that carry
        # extra metadata (module_attribute_bounded's bounded_attribute) —
        # consumed by resolve_contextual_stubs / resolve_stub_on_demand
        # within the same resolution call, keyed by stub id, and cleared at
        # the start of each batch pass so stale entries never leak.
        self._stub_strategy_meta: dict[str, dict[str, Any]] = {}
        # T33/T34: per-graph lazy indexes for the new resolution tiers —
        # module entity map (normalized repo-relative file -> MODULE entity),
        # INHERITS edge map (class id -> sorted base ids), class-name index.
        # Tuples of (id(graph), payload); rebuilt when the graph instance
        # changes (per build/patch), never mutated after construction.
        self._lazy_module_map: tuple[int, dict[str, "Entity"]] | None = None
        self._lazy_class_index: tuple[int, dict[str, list["Entity"]]] | None = None
        self._lazy_hierarchy_map: tuple[Any, Any] | None = None
        self._lazy_hierarchy_evidence: tuple[Any, dict[str, set[str]]] | None = None
        # Completion-pass telemetry from the latest build_graph run —
        # {"evaluated", "hits", "plugins"}; orchestrators merge hit counts
        # into run rule telemetry so completion-only rules don't show
        # phantom zero-hit fitness.
        self.rule_completion_stats: dict[str, Any] = {
            "evaluated": 0, "hits": {}, "plugins": {},
        }
        # Repo-relative normalization of stub.file keyed by the raw path —
        # `Path.resolve()` is a realpath syscall and the same absolute paths
        # repeat across thousands of contextual stubs, so the mapping is
        # cached once per distinct path for the indexer's lifetime.
        self._stub_file_norm: dict[str, str] = {}
        # Lazily populated effective BSG rules + the matching source/config
        # fingerprint (see _bsg_rules). None = not yet loaded.
        self._bsg_rules_loaded: list | None = None
        self._bsg_rules_fingerprint: str = ""
        # Stats from the same load_effective_rules call (rules_fingerprint,
        # plugin_files, builtin counts) — used by the T05 rule_stats payload.
        self._bsg_rules_stats: dict[str, Any] = {}
        self._bsg_fail_on_rule_error: bool = False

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
            cfg = get_config_cached()
            from batho_plugin.rule_engine import effective_rules_config
            rules_cfg = effective_rules_config(cfg)
            self._bsg_fail_on_rule_error = bool(
                rules_cfg.get("fail_on_rule_error", False)
            ) if isinstance(rules_cfg, dict) else False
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
        cfg = get_config_cached()
        parsing_cfg = dict(cfg.get("bsg", {}).get("parsing", {}))
        extraction_cfg = cfg.get("extraction", {})
        if "extract_parameters" in extraction_cfg:
            parsing_cfg["extract_parameters"] = extraction_cfg["extract_parameters"]
        if "extract_type_parameters" in extraction_cfg:
            parsing_cfg["extract_type_parameters"] = extraction_cfg["extract_type_parameters"]
        # T5 rationale layer: marker list + case sensitivity flow through to
        # the extractor's parsing config.
        if "rationale_markers" in extraction_cfg:
            parsing_cfg["rationale_markers"] = extraction_cfg["rationale_markers"]
        if "rationale_markers_case_sensitive" in extraction_cfg:
            parsing_cfg["rationale_markers_case_sensitive"] = extraction_cfg[
                "rationale_markers_case_sensitive"
            ]
        return parsing_cfg

    def get_unindexed_files(self) -> list[tuple[str, str]]:
        """Return list of files that could not be indexed (no extractor available).

        Returns:
            List of tuples (absolute_path, relative_path) for unindexed files.
        """
        return list(self._unindexed_files)

    def clear_unindexed_files(self) -> None:
        """Clear the list of unindexed files."""
        self._unindexed_files.clear()

    def get_file_snapshot(self, path_or_rel: str) -> Optional[FileSnapshot]:
        """Expose file snapshot from the unified cache."""
        if hasattr(self, "_cache") and self._cache is not None:
            return self._cache.get_file_snapshot(path_or_rel)
        return None

    def get_indexed_files(self) -> list[str]:
        """Return absolute paths of files indexed by the latest graph build."""
        return list(self._indexed_files)

    def get_precompiled_hashes(self) -> dict[str, str]:
        """Return the latest build's absolute-path -> content-hash map."""
        return dict(getattr(self, "_precompiled_hashes", {}) or {})

    def invalidate_ast_cache(self, paths: list[str] | None = None) -> None:
        """Clear cached AST entries for the given paths (or all when empty)."""
        cache = getattr(self, "_cache", None)
        if cache is None:
            return
        if not paths:
            cache.clear_ast_cache()
            return
        for path in paths:
            cache.delete_ast_by_path(path)

    # Entity types that should be registered as global symbols for cross-file
    # resolution. Mirrors rust-analyzer's DefMap and Pyright's binder: every
    # project-defined function/class/method/struct is globally resolvable.
    _GLOBAL_SYMBOL_ENTITY_TYPES = frozenset({
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.ENUM,
        EntityType.TRAIT,
    })

    def _register_project_symbols(self, graph: "GraphBackend", scope_manager: ScopeManager, root: Path | None = None) -> int:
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
        self, graph: "GraphBackend", scope_manager: ScopeManager,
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
        except OSError:
            pass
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
                ent_rel = ent_path.relative_to(root) if ent_path.is_absolute() else ent_path
            except ValueError:
                try:
                    ent_rel = ent_path.resolve().relative_to(root)
                except (ValueError, OSError):
                    continue
            topdir = ent_rel.parts[0] if len(ent_rel.parts) > 1 else ""
            prefix_by_topdir.setdefault(
                topdir, " ".join(ent.id.split(" ", 4)[:4]) + " "
            )
        default_prefix = (
            prefix_by_topdir.get("")
            or (prefix_by_topdir[min(prefix_by_topdir)] if prefix_by_topdir else "")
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
                        scope_manager.define_symbol(dv_dotted, mod_id, "MODULE", is_global=True)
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

    # Mapping from common type names to stdlib module paths, used by
    # _check_stdlib_method to verify that a method exists on a known type.
    _TYPE_TO_STDLIB_MODULE: Dict[str, str] = {
        # Rust prelude types
        "Option": "std::option::Option",
        "Result": "std::result::Result",
        "Iterator": "std::iter::Iterator",
        "Vec": "std::vec::Vec",
        "String": "std::string::String",
        "HashMap": "std::collections",
        "HashSet": "std::collections",
        "VecDeque": "std::collections",
        "BTreeMap": "std::collections",
        "BTreeSet": "std::collections",
        # JavaScript/TypeScript built-ins
        "Array": "Array.prototype",
        "Promise": "Promise",
    }

    @staticmethod
    def _lang_hint_for_stub(stub: Entity) -> str | None:
        """Language of the stub's importing file (T5 namespaced resolution).

        Derived from the file extension via the parser registry — the same
        table extraction used, so the hint matches registration keys.
        """
        stub_file = getattr(stub, "file", "") or ""
        if not stub_file:
            return None
        from batho.modules.extraction.submodules.parser_factory.registry import (
            get_language_for_extension,
        )
        return get_language_for_extension(Path(stub_file).suffix.lower())

    def _resolve_method_call(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> Optional[Any]:
        """Resolve a method call by inferring the receiver type.

        Implements rust-analyzer's two-phase method resolution:
        1. Infer the receiver variable's type from scope/declarations
        2. Look up the method on that type (inherent methods, then stdlib)

        Returns just the resolved SymbolInfo; the resolution pipeline uses
        ``_resolve_method_call_with_tier`` so per-source confidence tiers
        (annotated param vs assignment flow vs hints) reach the edge metadata.
        """
        res = self._resolve_method_call_with_tier(
            stub, graph, scope_manager, lang_hint,
            _file_param_type_cache, _assigned_by_scope_var,
        )
        return res[0] if res else None

    def _resolve_method_call_with_tier(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> "Optional[tuple[Any, str]]":
        """Like ``_resolve_method_call`` but returns ``(info, strategy_key)``
        where the strategy key reflects the inference source that produced
        the receiver type (``receiver_param`` 0.90, ``receiver_assignment``
        0.75, ``receiver_type`` 0.65 — T1 confidence tiers)."""
        target_name = stub.metadata.get("target_name", "")
        receiver_var = stub.metadata.get("receiver_var")
        if "." in target_name:
            parts = target_name.split(".")
            # For receiver-qualified refs (`svc.get_entity`) the stub key
            # itself encodes the receiver. Everything before the method
            # segment is the receiver chain — derive it from target_name
            # unconditionally: extraction stores only the FIRST segment in
            # receiver_var (`self.db.execute` → `self`), so trusting the
            # metadata would type the call by the enclosing class and
            # fabricate `Enclosing.execute` edges.
            receiver_var = ".".join(parts[:-1])
            method_name = parts[-1]
        else:
            method_name = target_name
        if not receiver_var or not method_name or receiver_var == method_name:
            return None

        # Deep receivers (`a.b.method`, `self.db.execute`) — the base var's
        # type does NOT type the call: `self.db.execute` is a call on the
        # attribute's type, not the enclosing class. Only infer when the
        # full attribute chain resolves to a symbol with a known type;
        # otherwise leave the stub unresolved rather than fabricate
        # `Enclosing.execute`-style edges.
        if "." in receiver_var:
            attr_type = self._resolve_receiver_attr_type(
                receiver_var, stub, graph, scope_manager,
                lang_hint,
                _file_param_type_cache, _assigned_by_scope_var,
            )
            if not attr_type:
                return None
            inferred = (attr_type, "receiver_type")
        else:
            # 1. Infer the receiver variable's declared type
            inferred = self._infer_variable_type_with_source(
                receiver_var, stub, graph, scope_manager,
                lang_hint, _file_param_type_cache, _assigned_by_scope_var,
            )
            if not inferred:
                return None
        var_type, tier = inferred

        # 2. Look up method on the type: try "Type.method_name"
        qualified = f"{var_type}.{method_name}"
        result = scope_manager.resolve_symbol_dotpath(qualified, lang_hint)
        if result:
            if getattr(result, "is_ambiguous", False):
                return None
            if result.is_external:
                # Synthesized external members aren't verified export hits;
                # route them through the shared registration+materialization
                # helper so endpoint/provenance invariants stay identical.
                _register_synthesized_external(
                    graph, scope_manager, result, qualified
                )
            return result, tier

        # 2b. Member scan — method entity names carry `_[paramhash]` suffixes
        # that dotpath cannot match. Resolve the inferred type to its entity
        # and scan its file for `<Type>.<method>[_hash]` members; for module
        # receivers (`graph_service.get_entity()`), scan for top-level
        # `<method>[_hash]` callables.
        type_info = scope_manager.resolve_symbol_strict(var_type, lang_hint)
        if type_info is not None and not type_info.is_external:
            type_ent = graph.get_entity(type_info.symbol_id)
            if type_ent is not None:
                if type_ent.type in _TYPE_LIKE_ENTITY_TYPES:
                    prefix = f"{type_ent.name}.{method_name}"
                    match = self._find_member_callable(graph, type_ent.file, prefix)
                    if match is not None:
                        return SymbolInfo(
                            symbol_id=match.id,
                            symbol_type=match.type.value,
                            scope_path=match.file,
                            is_external=False,
                        ), tier
                elif type_ent.type in (EntityType.MODULE, EntityType.NAMESPACE):
                    match = self._find_member_callable(graph, type_ent.file, method_name)
                    if match is not None:
                        return SymbolInfo(
                            symbol_id=match.id,
                            symbol_type=match.type.value,
                            scope_path=match.file,
                            is_external=False,
                        ), tier

        # 3. Check stdlib method table for the inferred type. The hit came
        # from the stdlib lookup, not receiver-type inference — stamp
        # `stdlib_method` (0.90 tier) so provenance and confidence survive
        # instead of flattening to the weakest `receiver_type` tier.
        stdlib = self._check_stdlib_method(var_type, method_name, scope_manager, lang_hint)
        return (stdlib, "stdlib_method") if stdlib is not None else None

    @staticmethod
    def _find_member_callable(
        graph: "GraphBackend", file_path: str, expected_name: str
    ) -> "Entity | None":
        """Find a callable entity in ``file_path`` whose name is
        ``expected_name`` optionally suffixed by the ``_[paramhash]``
        disambiguator (``get_entity`` matches ``get_entity_[800748]``).
        """
        # entities_by_file iterates a set — order is PYTHONHASHSEED-salted.
        # Collect all matches, prefer an exact-name hit over a paramhash
        # suffix, tie-break by entity id so the pick is deterministic.
        matches = [
            ent for ent in graph.entities_by_file(file_path)
            if ent.type in _CALLABLE_MEMBER_TYPES
            and _member_name_matches(ent.name, expected_name)
        ]
        if not matches:
            return None
        matches.sort(key=lambda e: (e.name != expected_name, e.id))
        return matches[0]

    def _infer_variable_type(
        self,
        var_name: str,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> Optional[str]:
        """Infer the type of a variable from multiple sources.

        Back-compat wrapper around ``_infer_variable_type_with_source`` that
        discards the confidence-tier key (used by on-demand resolution paths
        and tests that only need the type name).
        """
        res = self._infer_variable_type_with_source(
            var_name, stub, graph, scope_manager,
            lang_hint, _file_param_type_cache, _assigned_by_scope_var,
        )
        return res[0] if res else None

    def _infer_variable_type_with_source(
        self,
        var_name: str,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> "Optional[tuple[str, str]]":
        """Infer ``(type_name, strategy_key)`` for a variable.

        The strategy key carries the T1 confidence tier of the winning
        source: ``receiver_param`` (0.90) for annotated parameters,
        ``receiver_assignment`` (0.75) for assignment/DI-default flow,
        ``receiver_type`` (0.65) for hints/self/static/fallback sources.

        Type inference sources (from Pyright and rust-analyzer research):
        1. self/this -> enclosing class type (from caller_scope)
        (former sources 2 receiver_type-hint and 3 declared_type scan were
        removed: nothing in extraction ever wrote those metadata keys)
        4. Parameter annotation in the enclosing callable's signature
           (``graph_svc: GraphService = Depends(...)``) — works without
           ``extract_parameters`` since signatures are always stored.
        5. Assignment binding — ``svc = get_graph_service()`` — callee's
           return annotation or class name (captured via ``assigned_to``
           edge metadata at extraction time).
        6. The receiver name itself resolves to a type-like entity
           (``GraphService.get_entity()`` static/class access).
        """
        caller_scope = stub.metadata.get("caller_scope", "") or ""

        # Source 1: self/this -> enclosing class type
        if var_name in ("self", "this", "cls"):
            # caller_scope format: "batho <pm> <pkg> <ver> <path/to/Class/method>"
            parts = caller_scope.split()
            if len(parts) >= 5:
                scope_path = parts[4]
            else:
                scope_path = caller_scope
            # Walk the scope path segments from innermost outward looking for a class
            segments = scope_path.split("/")
            for seg in reversed(segments):
                seg = seg.split("#")[0].split("(")[0]
                if not seg or seg == var_name:
                    continue
                result = scope_manager.resolve_symbol_strict(seg)
                if result and result.symbol_type in (
                    "CLASS", "STRUCT", "TRAIT", "INTERFACE",
                ):
                    return seg, "receiver_type"
            # 1b: enclosing class via the caller entity's parent chain —
            # the scope path embeds `ClassName#method` for methods.
            caller_ent = graph.get_entity(caller_scope) if caller_scope else None
            while caller_ent is not None:
                if caller_ent.type in _TYPE_LIKE_ENTITY_TYPES:
                    return caller_ent.name, "receiver_type"
                parent_id = getattr(caller_ent, "parent_id", None)
                caller_ent = graph.get_entity(parent_id) if parent_id else None
            return None

        # Sources 2/3 removed: `stub.metadata["receiver_type"]` and
        # `entity.metadata["declared_type"]` were read here but nothing in
        # extraction ever wrote those keys — dead inference sources.
        stub_file = getattr(stub, "file", "")

        # Source 4: parameter annotation of the enclosing callable.
        # `caller_scope` IS the enclosing entity's id — its signature holds
        # `graph_svc: GraphService = Depends(get_graph_service)` even when
        # extract_parameters is off (signatures are always captured).
        caller_ent = graph.get_entity(caller_scope) if caller_scope else None
        if caller_ent is not None:
            sig = getattr(caller_ent, "signature", None)
            if sig:
                ann, default = _signature_param_map(sig).get(var_name, (None, None))
                if ann:
                    picked = _pick_type_ident(ann)
                    if picked:
                        return picked, "receiver_param"
                if default:
                    picked = self._default_expr_type(default, graph, scope_manager, lang_hint)
                    if picked:
                        return picked, "receiver_assignment"

        # Source 5: assignment binding — `svc = get_graph_service()` records
        # `assigned_to: "svc"` on the callee's edge at extraction time.
        # Bindings carry the assignment's line (edge ``line_number``): only
        # assignments at or before the call site (``stub.start_line``) are
        # eligible and the latest wins, so a reassignment
        # (``svc = a(); svc.x(); svc = b(); svc.y()``) infers ``y`` from ``b``,
        # not ``a``. A call that precedes every assignment gets no type from
        # this source — a later assignment cannot have influenced it. Edges
        # without positions (legacy artifacts) fall back to first-match order.
        if caller_scope and _assigned_by_scope_var is not None:
            bindings = _assigned_by_scope_var.get((caller_scope, var_name), ())
            positioned = [b for b in bindings if b[0] is not None]
            stub_line = getattr(stub, "start_line", 0) or 0
            if positioned and stub_line:
                eligible = [b for b in positioned if b[0] <= stub_line]
                if eligible:
                    _line, target_id, inner_callee = max(eligible, key=lambda c: c[0])
                    picked = self._call_result_type(
                        target_id, inner_callee, graph, scope_manager, lang_hint
                    )
                    if picked:
                        return picked, "receiver_assignment"
                    # Strict: the latest binding defines the variable's type;
                    # if its callee's type is unknown, an earlier binding
                    # must not shadow it.
                    return None
            else:
                # No usable position on the stub (or no positioned bindings):
                # fall back to first-match order, in capture sequence.
                for _line, target_id, inner_callee in bindings:
                    picked = self._call_result_type(
                        target_id, inner_callee, graph, scope_manager, lang_hint
                    )
                    if picked:
                        return picked, "receiver_assignment"

        # Source 5b: import alias — `import pyarrow as pa` binds the local
        # name pa to the pyarrow module. Captured at stub creation into
        # stub.metadata["receiver_aliases"] (file-local by Python semantics).
        aliases = (getattr(stub, "metadata", None) or {}).get("receiver_aliases") or {}
        if var_name in aliases:
            return aliases[var_name], "receiver_alias"

        # Source 6: the receiver name itself resolves to a type-like entity —
        # `GraphService.get_entity()` (staticmethod/class access) or an
        # imported module (`graph_service.get_entity()` returns the MODULE
        # entity; member scan in _resolve_method_call handles it via
        # the module branch, but returning the name here lets the type
        # resolution proceed for both cases).
        if var_name:
            info = scope_manager.resolve_symbol_strict(var_name, lang_hint)
            if info is not None:
                ent = graph.get_entity(info.symbol_id)
                if ent is not None and (
                    ent.type in _TYPE_LIKE_ENTITY_TYPES
                    or ent.type in (EntityType.MODULE, EntityType.NAMESPACE)
                ):
                    # Type-like access (`GraphService.get_entity()`) or an
                    # imported module (`graph_service.get_entity()`) — the
                    # member scan handles modules via the module branch.
                    return ent.name, "receiver_type"
                # External module alias (`import pyarrow as pa`): the module
                # qname types the receiver — member lookup synthesizes under
                # it via dotpath prefix rules.
                if info.is_external and info.symbol_id.endswith("/"):
                    qname = _external_qualified_name(info.symbol_id)
                    if qname:
                        return qname, "receiver_type"

        # Source 4b (weakest): file-wide parameter annotations — same param
        # name annotated elsewhere in the file.
        if stub_file:
            if _file_param_type_cache is not None:
                if stub_file not in _file_param_type_cache:
                    fmap: dict[str, str] = {}
                    # entities_by_file iterates a set — process the enclosing
                    # callable's signature first, then entities sorted by id,
                    # so first-wins ties resolve deterministically.
                    _ents = sorted(
                        graph.entities_by_file(stub_file), key=lambda e: e.id
                    )
                    _ents.sort(key=lambda e: e.id != caller_scope)
                    for entity in _ents:
                        esig = getattr(entity, "signature", None)
                        if not esig:
                            continue
                        for pname, (ann, _default) in _signature_param_map(esig).items():
                            if ann and pname not in fmap:
                                picked = _pick_type_ident(ann)
                                if picked:
                                    fmap[pname] = picked
                    _file_param_type_cache[stub_file] = fmap
                picked = _file_param_type_cache[stub_file].get(var_name)
                if picked:
                    return picked, "receiver_type"

        return None

    def _resolve_receiver_attr_type(
        self,
        receiver_chain: str,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> Optional[str]:
        """Type of a multi-segment receiver chain (``a.b`` in ``a.b.m()``).

        Tries the chain itself as a symbol (``pkg.sub`` module paths,
        ``Outer.Inner`` nested types); ``self.attr``/``this.attr``/``cls.attr``
        chains additionally try the enclosing-class-qualified attribute
        (``MyClass.db``) since instance attributes register under the class.
        Returns the resolved key for type-like/module targets; None when the
        intermediate attribute's type is unknowable — the caller then leaves
        the stub unresolved rather than guessing the base variable's type.
        """
        candidates = [receiver_chain]
        base, _, rest = receiver_chain.partition(".")
        if base in ("self", "this", "cls") and rest:
            enclosing = self._infer_variable_type_with_source(
                base, stub, graph, scope_manager,
                lang_hint, _file_param_type_cache, _assigned_by_scope_var,
            )
            if enclosing:
                candidates.insert(0, f"{enclosing[0]}.{rest}")
        for cand in candidates:
            info = scope_manager.resolve_symbol_strict(cand, lang_hint)
            if info is None or info.is_external:
                continue
            ent = graph.get_entity(info.symbol_id)
            if ent is None:
                continue
            if ent.type in _TYPE_LIKE_ENTITY_TYPES or ent.type in (
                EntityType.MODULE, EntityType.NAMESPACE
            ):
                return cand
        return None

    def _default_expr_type(
        self,
        default_text: str,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
    ) -> Optional[str]:
        """Type implied by a parameter default expression.

        ``Depends(get_graph_service)`` → tries `Depends` (external → skipped),
        then inner call `get_graph_service` → its return annotation.
        Iterates callables outermost→innermost so ``x = f(g())`` binds ``f``'s
        return type, not ``g``'s.
        """
        # DI-wrapper inner callee: `Depends(get_svc)` / `Depends(get_svc())`
        # — when the outer callee resolves external (`fastapi.Depends`) or
        # produces no type, the sole call/ident argument is the real type
        # producer (mirrors the `assigned_inner` threading of the Source-5
        # assignment path). Without it a bare `Depends` types the var as
        # `fastapi.Depends` and member calls fabricate external edges.
        for m in re.finditer(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\(", default_text):
            picked = self._call_result_type(
                m.group(1),
                _single_call_arg_ident(default_text, m.end()),
                graph, scope_manager, lang_hint,
            )
            if picked:
                return picked
        return None

    def _call_result_type(
        self,
        callee: str,
        inner_callee: str | None,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
    ) -> Optional[str]:
        """Type produced by calling ``callee`` — its return annotation, or the
        class name itself when the callee resolves to a type (constructor).

        ``callee`` may be an entity_id (resolved edge target), an
        ``unresolved:`` stub id, or a bare callee name. ``inner_callee`` is the
        single-call-argument wrapper's inner callee (e.g. ``get_graph_service``
        inside ``Depends(get_graph_service)``) tried when the outer callee
        yields no type.
        """
        ent = graph.get_entity(callee)
        names: tuple[str, ...] | None = None
        if callee.startswith("unresolved:"):
            # The callee is a contextual stub. The stub entity may already
            # exist in the graph (EXTERNAL_SYMBOL) — typing off the stub id
            # itself is meaningless; recover the real callee ref from the
            # stub's target_name metadata (falling back to the id tail).
            callee_key = (
                (ent.metadata or {}).get("target_name") if ent is not None else None
            ) or callee.rsplit("::", 1)[-1]
            names = (callee_key, callee_key.rsplit(".", 1)[-1])
            ent = None
        elif ent is None:
            names = (callee,)
        if names is not None:
            # Stub id or bare callee name — resolve it (full dotted form
            # first, then last segment).
            for callee_name in names:
                info = scope_manager.resolve_symbol_dotpath(callee_name, lang_hint)
                if info is not None and info.is_external:
                    # External constructor/type — no entity may be
                    # materialized yet; the qualified name still types the
                    # binding (e.g. `app = FastAPI()` → `fastapi.FastAPI`).
                    # A DI wrapper's inner callee is preferred when present
                    # (`x = Depends(get_svc())` types x as get_svc's return);
                    # when the inner callee yields no type the wrapper's own
                    # qname must NOT be returned — `x = Depends(<unresolvable>)`
                    # must not type `x` as `fastapi.Depends`.
                    if inner_callee:
                        return self._call_result_type(
                            inner_callee, None, graph, scope_manager, lang_hint
                        )
                    qname = _external_qualified_name(info.symbol_id)
                    if qname and (
                        qname.rsplit(".", 1)[-1][:1].isupper()
                        or info.symbol_id.endswith("/")
                    ):
                        # Module externals (`pa = pyarrow`) type the binding
                        # regardless of case — the member lookup synthesizes
                        # under the module qname.
                        return qname
                    continue
                if info is not None:
                    ent = graph.get_entity(info.symbol_id)
                    break

        if ent is not None:
            if ent.type in _TYPE_LIKE_ENTITY_TYPES:
                return ent.name
            if ent.type in _CALLABLE_MEMBER_TYPES:
                rt = _return_type_name(getattr(ent, "signature", None))
                if rt:
                    return rt
            if ent.type == EntityType.EXTERNAL_SYMBOL:
                # External constructor (`app = FastAPI()`) — the binding's
                # type is the external class; member joins synthesize under
                # its qualified name via dotpath prefix rules. Only
                # capitalized externals count as type producers —
                # `x = pkg.func()` must not fabricate `pkg.func.member`.
                # A DI wrapper's inner callee (`x = Depends(get_svc())`)
                # still wins when it yields a type — and when it doesn't, the
                # wrapper's qname is wrong rather than merely unknown.
                if inner_callee:
                    return self._call_result_type(
                        inner_callee, None, graph, scope_manager, lang_hint
                    )
                qname = _external_qualified_name(ent.id)
                if qname and (
                    qname.rsplit(".", 1)[-1][:1].isupper()
                    or ent.id.endswith("/")
                ):
                    # Module externals (`pa = pyarrow`) type the binding
                    # regardless of case — the member lookup synthesizes
                    # under the module qname.
                    return qname

        if inner_callee:
            return self._call_result_type(inner_callee, None, graph, scope_manager, lang_hint)
        return None

    def _resolve_package_alias(
        self,
        target_name: str,
        scope_manager: ScopeManager,
        lang_hint: str | None,
    ) -> Optional[Any]:
        """Resolve an import-path ref against file-path-registered modules.

        Refs use the *import* namespace (`app.services.errors.ServiceError`,
        `@/components/x.Button`); project symbols register under the *file
        path* (`backend.app.services.errors.ServiceError`). Two derived
        bridges, both name-free (T11):

        - tsconfig/manifest alias pairs rewrite the ref prefix
          (`@/…` → `src/…`).
        - module-suffix alignment: split the ref into (module, symbol) at
          each boundary and match the module part as a path suffix against
          registered MODULE keys — unique suffix only; ambiguous suffixes
          are skipped rather than fabricating an edge.
        """
        index = getattr(scope_manager, "_batho_module_suffix_index", None)
        alias_pairs = getattr(scope_manager, "_batho_alias_pairs", None)
        if index is None or alias_pairs is None:
            root = self._root or get_active_root()
            _, alias_pairs = manifest_roots_and_aliases(root) if root else ([], [])
            index = build_module_suffix_index(scope_manager)
            scope_manager._batho_module_suffix_index = index
            scope_manager._batho_alias_pairs = alias_pairs
        if not index:
            return None

        for cand in alias_candidates(target_name, alias_pairs):
            parts = cand.split(".")
            for i in range(len(parts) - 1, 0, -1):
                mod, sym = ".".join(parts[:i]), ".".join(parts[i:])
                keys = index.get(mod)
                if keys and len(keys) == 1:
                    info = scope_manager.resolve_symbol_strict(
                        f"{next(iter(keys))}.{sym}", lang_hint
                    )
                    if (
                        info is not None
                        and not info.is_external
                        and not getattr(info, "is_ambiguous", False)
                    ):
                        return info
            # The whole ref may name a module itself (`app.services.errors`).
            keys = index.get(cand)
            if keys and len(keys) == 1:
                info = scope_manager.resolve_symbol_strict(next(iter(keys)), lang_hint)
                if (
                    info is not None
                    and not info.is_external
                    and not getattr(info, "is_ambiguous", False)
                ):
                    return info
        return None

    def _check_stdlib_method(
        self, var_type: str, method_name: str, scope_manager: ScopeManager,
        lang_hint: str | None = None,
    ) -> Optional[Any]:
        """Check if method_name is a known stdlib method on var_type.

        Uses the StdlibSymbolTable to verify the method exists on the type,
        then resolves the stdlib module as the resolution target.
        """
        from batho.modules.dependency.stdlib_tables import StdlibSymbolTable

        table = StdlibSymbolTable()
        module_path = self._TYPE_TO_STDLIB_MODULE.get(var_type, var_type)

        # Try Rust first (most common case for the tokenizers benchmark),
        # then JavaScript/TypeScript.
        for lang in ("rust", "javascript", "typescript"):
            methods = table.get_symbols(lang, module_path)
            if methods and method_name in methods:
                return scope_manager.resolve_symbol_dotpath(module_path, lang_hint)

        return None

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
        - Lazy mode: when ``lazy=True``, stubs are not resolved upfront.
          They remain in ``"pending"`` state and can be resolved on-demand
          via :meth:`resolve_stub_on_demand`. This implements the
          rust-analyzer/Pyright on-demand evaluation pattern, avoiding
          the cost of resolving stubs that no query will ever reference.
        """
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

        # Phase 5: Lazy mode — skip upfront resolution entirely.
        # Stubs will be resolved on-demand by resolve_stub_on_demand().
        if lazy:
            pending = sum(
                1 for s in stubs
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
        _assigned_by_scope_var: dict[tuple[str, str], list[tuple[int | None, str, str | None]]] = defaultdict(list)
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
            self.logger.debug("checking_stub", stub_id=stub.id, target_name=target_name, caller_scope=caller_scope)
            if not target_name:
                continue

            resolved_info, strategy, all_candidates = self._resolve_stub_with_candidates(
                stub, graph, scope_manager, siblings_by_scope,
                _file_param_type_cache, _assigned_by_scope_var,
            )

            if resolved_info:
                self.logger.debug("stub_resolved", stub_id=stub.id, target_id=resolved_info.symbol_id)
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
        self._lazy_hierarchy_evidence = None

        # Phase 4: Tag resolved stubs with confidence and resolution strategy
        for stub_id, target_id in stub_to_target.items():
            stub = graph.get_entity(stub_id)
            if stub:
                strategy = stub_to_strategy.get(stub_id, "exact_match")
                updated_meta = dict(stub.metadata)
                updated_meta["stub_resolution_state"] = "resolved"
                updated_meta["resolved_target_id"] = target_id
                updated_meta["resolution_strategy"] = strategy
                updated_meta["resolution_confidence"] = self._resolution_confidence_map().get(strategy, 0.5)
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
            entity_meta.update({
                "stub_resolution_state": "resolved",
                "resolved_target_id": target_id,
                "resolution_strategy": strategy,
                "resolution_confidence": confidence,
            })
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

    # ------------------------------------------------------------------
    # T33/T34 resolution tiers: Python relative imports, intra-class
    # `self.<name>` members, module-bounded attribute reads. All three are
    # strictly additive (gated on `primary_info is None` in the cascade) and
    # deterministic: identical inputs produce identical targets, in turn —
    # per-graph lazy indexes are keyed lookups and every multi-result scan
    # tie-breaks by (exact-name, id).
    # ------------------------------------------------------------------

    def _norm_rel_path(self, raw_file: str) -> str | None:
        """Repo-relative posix form of an entity file path (memoized).

        Shares the `stub.file` normalization memo — same transformation,
        same cache, one realpath syscall per distinct raw path.
        """
        if not raw_file:
            return None
        cached = self._stub_file_norm.get(raw_file)
        if cached is not None:
            return cached or None
        norm = raw_file
        fp = Path(raw_file)
        if fp.is_absolute() and self._root is not None:
            try:
                norm = fp.resolve().relative_to(self._root).as_posix()
            except (ValueError, OSError):
                norm = fp.as_posix().lstrip("/")
        self._stub_file_norm[raw_file] = norm
        return norm or None

    def _module_entity_map(self, graph: "GraphBackend") -> dict[str, "Entity"]:
        """Normalized repo-relative file path -> MODULE entity, per graph.

        O(#modules) once per graph instance; a module entity is minted for
        every indexed source file (including zero-entity marker files), so
        a hit doubles as the "tracked in this scan" check for candidate
        module files — files outside the scan scope stay pending (T33 F2,
        T34 F2 honest negatives).
        """
        maps_key = id(graph)
        cached = self._lazy_module_map
        if cached is not None and cached[0] == maps_key:
            return cached[1]
        out: dict[str, Entity] = {}
        for ent in sorted(graph.entities_by_type(EntityType.MODULE), key=lambda e: e.id):
            rel = self._norm_rel_path(getattr(ent, "file", "") or "")
            if rel and rel not in out:
                out[rel] = ent
        self._lazy_module_map = (maps_key, out)
        return out

    def _class_name_index(self, graph: "GraphBackend") -> dict[str, list["Entity"]]:
        """Type-like entity name -> id-sorted entities, per graph.

        Backs the T34 legacy-artifact fallback: when caller_scope is not a
        live entity id (older artifacts carry invocation suffixes), the
        enclosing class is recovered from the id tail plus a directory hint.
        """
        maps_key = id(graph)
        cached = self._lazy_class_index
        if cached is not None and cached[0] == maps_key:
            return cached[1]
        out: dict[str, list[Entity]] = {}
        for etype in sorted(_TYPE_LIKE_ENTITY_TYPES, key=lambda t: t.name):
            for ent in sorted(graph.entities_by_type(etype), key=lambda e: e.id):
                out.setdefault(ent.name, []).append(ent)
        for entries in out.values():
            entries.sort(key=lambda e: e.id)
        self._lazy_class_index = (maps_key, out)
        return out

    def _member_in_module(
        self, graph: "GraphBackend", mod_ent: "Entity", member: str,
    ) -> "Entity | None":
        """Entity named `member` (hash-suffix tolerant) in the module's file.

        Same matching convention as the receiver tiers (`_member_name_matches`
        allows the `_[hash]` mangling suffix); deterministic pick — exact
        unmangled name first, then id order.
        """
        matches = [
            ent for ent in graph.entities_by_file(getattr(mod_ent, "file", "") or "")
            if ent.type in _RELATIVE_MEMBER_TYPES
            and _member_name_matches(ent.name, member)
        ]
        if not matches:
            return None
        matches.sort(key=lambda e: (e.name != member, e.id))
        return matches[0]

    def _module_has_named_member(
        self, graph: "GraphBackend", mod_ent: "Entity", name: str,
    ) -> bool:
        """Whether ANY entity in the module's file answers to `name` (T34).

        No type filter: if the trailing attribute resolves to anything in
        the module, the bounded tier must not coarsen it — the reference
        stays pending instead (F2 honest negative).
        """
        for ent in graph.entities_by_file(getattr(mod_ent, "file", "") or ""):
            if _member_name_matches(ent.name, name):
                return True
        return False

    def _resolve_python_relative_import(
        self,
        graph: "GraphBackend",
        target_name: str,
        stub_file: str,
        lang_hint: str | None,
    ) -> "tuple[SymbolInfo, str] | None":
        """T33: Python dotted-relative import resolution.

        `from .writer import read_ipc_table` captures target_name
        '.writer.read_ipc_table'; the leading-dot count addresses the
        importer's package chain (PEP 328), the package-roots machinery
        bounds ascents at the top-level package, and the module/member split
        tries the longest module prefix that is a tracked file. The member
        must name an entity in the resolved module — an absent member stays
        pending (T34's module-bounded tier is a separate, explicit decision
        and is deliberately not smuggled in here).

        Returns `(SymbolInfo, 'relative_path')` or None.
        """
        if lang_hint != "python" or not stub_file or self._root is None:
            return None
        if _PY_RELATIVE_IMPORT_RE.fullmatch(target_name) is None:
            return None
        dots = len(target_name) - len(target_name.lstrip("."))
        rest_parts = target_name[dots:].split(".")
        importer_parts = stub_file.split("/")
        mod_map = self._module_entity_map(graph)
        for i in range(len(rest_parts), 0, -1):
            mod_parts = rest_parts[:i]
            member_parts = rest_parts[i:]
            # `from mod import name` — the member is always one identifier;
            # longer tails cannot be an import shape and must not be guessed.
            if len(member_parts) > 1:
                continue
            candidates = relative_import_candidates(
                self._root, importer_parts, dots, mod_parts,
            )
            if candidates is None:
                # Package-context failure is shape-independent — no split
                # can rescue it (ascent escapes the package, or the importer
                # has no package at all).
                return None
            mod_ent = None
            for cand_parts in candidates:
                cand_base = "/".join(cand_parts)
                for ext in (".py", ".pyi"):
                    mod_ent = mod_map.get(cand_base + ext)
                    if mod_ent is not None:
                        break
                if mod_ent is not None:
                    break
            if mod_ent is None:
                continue
            if not member_parts:
                # The whole dotted remainder is a module (`from . import b`,
                # `from .. import models`) — resolve the module entity.
                return (
                    SymbolInfo(
                        symbol_id=mod_ent.id,
                        symbol_type=mod_ent.type.value,
                        scope_path=mod_ent.file,
                        is_external=False,
                    ),
                    "relative_path",
                )
            match = self._member_in_module(graph, mod_ent, member_parts[0])
            if match is None:
                continue  # member absent — try the next (shorter) module split
            return (
                SymbolInfo(
                    symbol_id=match.id,
                    symbol_type=match.type.value,
                    scope_path=match.file,
                    is_external=False,
                ),
                "relative_path",
            )
        return None

    def _enclosing_class_entity(
        self, stub: "Entity", graph: "GraphBackend",
    ) -> "Entity | None":
        """The class entity enclosing the stub's caller, or None.

        Primary: the caller entity's parent chain (a method entity's parent
        is its class; the walk stops at the first type-like entity).
        Fallback for legacy artifacts whose caller_scope is not a live
        entity id: parse the class name out of the id tail and locate the
        class entity through the per-graph name index, directory-hinted by
        the scope path. Ambiguous matches stay unresolved — no resolution.
        """
        caller_scope = stub.metadata.get("caller_scope") or ""
        if not caller_scope:
            return None
        caller_ent = graph.get_entity(caller_scope)
        entity = caller_ent
        seen: set[str] = set()
        while entity is not None and entity.id not in seen:
            seen.add(entity.id)
            if entity.type in _TYPE_LIKE_ENTITY_TYPES:
                return entity
            parent_id = getattr(entity, "parent_id", None)
            entity = graph.get_entity(parent_id) if parent_id else None
        if caller_ent is not None:
            return None  # live caller entity but no type-like ancestor
        # Legacy caller_scope (`.../<Class>#<method>_[hash]().@76`): the
        # class name is the tail segment before the first '#'; the scope
        # path (everything after the 4 id-space fields) provides the
        # directory hint.
        tail = caller_scope.rsplit("/", 1)[-1].split("#", 1)[0]
        if not _PY_IDENTIFIER_RE.fullmatch(tail):
            return None
        scope_path = caller_scope
        if caller_scope.count(" ") >= 4:
            scope_path = caller_scope.split(" ", 4)[4]
        scope_path = scope_path.split("#", 1)[0].split("(", 1)[0]
        dir_hint = scope_path.rsplit("/", 1)[0] if "/" in scope_path else ""
        matches = []
        for ent in self._class_name_index(graph).get(tail, ()):
            ent_rel = self._norm_rel_path(getattr(ent, "file", "") or "") or ""
            if not dir_hint or ent_rel == dir_hint or ent_rel.startswith(dir_hint + "/"):
                matches.append(ent)
        # Ambiguous fallback matches stay unresolved (no id/name winner).
        return matches[0] if len(matches) == 1 else None

    _HIERARCHY_CLASS_TYPES: frozenset[EntityType] = frozenset({
        EntityType.CLASS,
        EntityType.INTERFACE,
        EntityType.TRAIT,
        EntityType.STRUCT,
    })
    _HIERARCHY_EVIDENCE_REL_TYPES: frozenset[RelationshipType] = frozenset({
        RelationshipType.IMPORTS,
        RelationshipType.READS,
        RelationshipType.USES,
        RelationshipType.REFERENCES,
        RelationshipType.INHERITS,
        RelationshipType.IMPLEMENTS,
    })

    def _hierarchy_module_keys(self, raw_file: str) -> list[str]:
        rel = self._norm_rel_path(raw_file or "")
        if not rel:
            return []
        parts = list(Path(rel).with_suffix("").parts)
        if parts and parts[-1] in ("__init__", "index", "mod", "lib", "main"):
            # Only strip markers for their own extensions — a Dart/Zig file
            # named main.dart still owns its module name.
            suffix = Path(rel).suffix.lower()
            if parts[-1] == "__init__" or suffix in self._JS_EXTS or suffix == ".rs":
                parts = parts[:-1]
        if not parts:
            return []
        keys = [".".join(parts)]
        if self._root is not None:
            try:
                from batho.modules.extraction.package_roots import (
                    derived_module_variants,
                )

                for dv in derived_module_variants(self._root, parts):
                    key = ".".join(dv)
                    if key and key not in keys:
                        keys.append(key)
            except Exception as exc:
                self.logger.debug(
                    "hierarchy_module_variants_failed",
                    file=raw_file,
                    error=str(exc),
                )
        return keys

    def _hierarchy_index(self, graph: "GraphBackend") -> tuple[
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, str],
    ]:
        """Collision-preserving hierarchy name index for ``graph``.

        No name entry is overwritten: every key maps to the full sorted set
        of candidate entity ids. Qualified keys (module-path + class name)
        let import evidence pick one duplicate class deterministically.
        """
        entity_version = getattr(graph, "entity_structure_version", None)
        if entity_version is None:
            entity_version = len(graph.entities)
        maps_key = (id(graph), entity_version)
        cached = self._lazy_hierarchy_map
        if cached is not None and cached[0] == maps_key:
            return cached[1]
        class_names: dict[str, set[str]] = {}
        qualified: dict[str, set[str]] = {}
        module_names: dict[str, set[str]] = {}
        file_by_id: dict[str, str] = {}
        for ent in sorted(graph.entities.values(), key=lambda e: e.id):
            if ent.is_contextual_stub:
                continue
            if ent.type in self._HIERARCHY_CLASS_TYPES:
                rel = self._norm_rel_path(getattr(ent, "file", "") or "")
                if rel:
                    file_by_id[ent.id] = rel
                class_names.setdefault(ent.name, set()).add(ent.id)
                if "." in ent.name:
                    tail = ent.name.rsplit(".", 1)[-1]
                    class_names.setdefault(tail, set()).add(ent.id)
                    qualified.setdefault(ent.name, set()).add(ent.id)
                for mod_key in self._hierarchy_module_keys(getattr(ent, "file", "") or ""):
                    qualified.setdefault(f"{mod_key}.{ent.name}", set()).add(ent.id)
                    if "." in ent.name:
                        tail = ent.name.rsplit(".", 1)[-1]
                        qualified.setdefault(f"{mod_key}.{tail}", set()).add(ent.id)
            elif ent.type == EntityType.MODULE:
                if ent.name:
                    module_names.setdefault(ent.name, set()).add(ent.id)
                stem = Path(getattr(ent, "file", "") or "").stem
                if stem:
                    module_names.setdefault(stem, set()).add(ent.id)
        payload = (class_names, qualified, module_names, file_by_id)
        self._lazy_hierarchy_map = (maps_key, payload)
        return payload

    def _hierarchy_name_map(self, graph: "GraphBackend") -> dict[str, str]:
        """Unique-name -> entity id map (ambiguous names are omitted)."""
        class_names, qualified, module_names, _ = self._hierarchy_index(graph)
        out: dict[str, str] = {}
        for mapping in (class_names, qualified, module_names):
            for name in sorted(mapping):
                ids = mapping[name]
                if len(ids) == 1 and name not in out:
                    out[name] = next(iter(ids))
        return out

    def _hierarchy_evidence(self, graph: "GraphBackend") -> dict[str, set[str]]:
        """Import/reference evidence: entity id -> imported class ids.

        Reads only graph evidence (retargeted/reads relationships and
        contextual stub target names resolved against the qualified index);
        ambiguous edges never vote.
        """
        entity_version = getattr(graph, "entity_structure_version", None)
        if entity_version is None:
            entity_version = len(graph.entities)
        relationship_version = getattr(graph, "relationship_version", None)
        if relationship_version is None:
            relationship_version = len(graph.relationships)
        maps_key = (id(graph), entity_version, relationship_version)
        cached = self._lazy_hierarchy_evidence
        if cached is not None and cached[0] == maps_key:
            return cached[1]
        _class_names, qualified, _module_names, file_by_id = self._hierarchy_index(graph)
        evidence: dict[str, set[str]] = defaultdict(set)

        def _add_name(src_id: str, target_name: str) -> None:
            norm = self._normalize_ref_token(target_name)
            for cid in qualified.get(norm, ()):
                if cid in file_by_id:
                    evidence[src_id].add(cid)

        for rel in sorted(
            graph.relationships,
            key=lambda r: (r.source_id, r.target_id, str(r.type)),
        ):
            meta = rel.metadata or {}
            if meta.get("ambiguous"):
                continue
            if rel.type not in self._HIERARCHY_EVIDENCE_REL_TYPES:
                continue
            target_ent = graph.get_entity(rel.target_id)
            if target_ent is None:
                continue
            if target_ent.type in self._HIERARCHY_CLASS_TYPES and target_ent.id in file_by_id:
                evidence[rel.source_id].add(target_ent.id)
            elif target_ent.is_contextual_stub:
                tname = (target_ent.metadata or {}).get("target_name")
                if tname:
                    _add_name(rel.source_id, str(tname))

        for ent in sorted(graph.entities.values(), key=lambda e: e.id):
            if not ent.is_contextual_stub:
                continue
            meta = ent.metadata or {}
            if meta.get("ambiguous"):
                continue
            tname = meta.get("target_name")
            caller_scope = meta.get("caller_scope")
            if tname and caller_scope:
                _add_name(str(caller_scope), str(tname))
        self._lazy_hierarchy_evidence = (maps_key, evidence)
        return evidence

    def _hierarchy_candidate_ids(
        self, ref: str, index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
    ) -> tuple[list[str], bool]:
        class_names, qualified, _module_names, _file_by_id = index
        normalized = self._normalize_ref_token(ref)
        if not normalized:
            return [], False
        if "." in normalized:
            exact = qualified.get(normalized)
            if exact:
                return sorted(exact), True
            tail = normalized.rsplit(".", 1)[-1]
            return sorted(class_names.get(tail, ())), False
        return sorted(class_names.get(normalized, ())), False

    def _resolve_hierarchy_ref(
        self,
        graph: "GraphBackend",
        entity: "Entity",
        ref: str,
        index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
        evidence: dict[str, set[str]],
    ) -> str | None:
        """Resolve one base/extends/implements ref with evidence, or None.

        Order: exact qualified match, import evidence visible in the
        referencing class, same-file (same-module) class, then explicit
        ambiguity (None) — never an arbitrary duplicate-name winner.
        """
        candidates, exact_qualified = self._hierarchy_candidate_ids(ref, index)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        if exact_qualified:
            ev_ids = sorted(set(candidates) & evidence.get(entity.id, set()))
            if len(ev_ids) == 1:
                return ev_ids[0]
            return None
        ev_ids = sorted(set(candidates) & evidence.get(entity.id, set()))
        if len(ev_ids) == 1:
            return ev_ids[0]
        if len(ev_ids) > 1:
            return None
        file_by_id = index[3]
        ent_file = file_by_id.get(entity.id)
        if ent_file:
            same_file = [
                cid for cid in candidates
                if file_by_id.get(cid) == ent_file
            ]
            if len(same_file) == 1:
                return same_file[0]
        return None

    def _class_base_ids(
        self,
        graph: "GraphBackend",
        class_ent: "Entity",
        index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
        evidence: dict[str, set[str]],
    ) -> list[str]:
        metadata = dict(class_ent.metadata or {})
        refs: list[str] = []
        for raw in (metadata.get("bases"), metadata.get("extends")):
            refs.extend(self._extract_type_references(raw))
        ordered: list[str] = []
        seen: set[str] = set()
        for ref in refs:
            target_id = self._resolve_hierarchy_ref(
                graph, class_ent, ref, index, evidence
            )
            if target_id and target_id != class_ent.id and target_id not in seen:
                seen.add(target_id)
                ordered.append(target_id)
        return ordered

    def _mro_linearization(
        self,
        graph: "GraphBackend",
        class_ent: "Entity",
        index: tuple[
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, set[str]],
            dict[str, str],
        ],
        evidence: dict[str, set[str]],
        cache: dict[str, list[str]],
        stack: set[str],
    ) -> list[str]:
        cached = cache.get(class_ent.id)
        if cached is not None:
            return cached
        if class_ent.id in stack or len(stack) >= _MRO_MAX_DEPTH:
            return [class_ent.id]
        next_stack = set(stack)
        next_stack.add(class_ent.id)
        bases = self._class_base_ids(graph, class_ent, index, evidence)
        seqs: list[list[str]] = []
        for base_id in bases:
            base_ent = graph.get_entity(base_id)
            if base_ent is None or base_ent.type not in _TYPE_LIKE_ENTITY_TYPES:
                continue
            seqs.append(
                self._mro_linearization(
                    graph, base_ent, index, evidence, cache, next_stack
                )
            )
        if not seqs:
            cache[class_ent.id] = [class_ent.id]
            return cache[class_ent.id]
        seqs.append(list(bases))
        order = [class_ent.id]
        pending = [list(seq) for seq in seqs]
        while any(pending):
            nonempty = [seq for seq in pending if seq]
            candidate = None
            for seq in nonempty:
                head = seq[0]
                if all(head not in other[1:] for other in nonempty):
                    candidate = head
                    break
            if candidate is None:
                # Inconsistent/cyclic hierarchy: degrade to left-to-right
                # declared order (never entity-id order).
                for seq in nonempty:
                    for cid in seq:
                        if cid not in order:
                            order.append(cid)
                break
            if candidate not in order:
                order.append(candidate)
            for seq in pending:
                if seq and seq[0] == candidate:
                    seq.pop(0)
        cache[class_ent.id] = order
        return order

    def _mro_member_lookup(
        self,
        graph: "GraphBackend",
        class_ent: "Entity",
        member: str,
    ) -> "Entity | None":
        """First base-class member along the C3-ish declared-base MRO.

        Base refs resolve through the same collision-preserving, evidence-
        aware hierarchy index as relation derivation. Declared base order is
        preserved (A before B), never sorted by entity id. Cycles are
        guarded and depth is capped — honest pending, never a hang.
        """
        index = self._hierarchy_index(graph)
        evidence = self._hierarchy_evidence(graph)
        order = self._mro_linearization(
            graph, class_ent, index, evidence, {}, set()
        )
        for class_id in order[1:]:
            base_ent = graph.get_entity(class_id)
            if base_ent is None or base_ent.type not in _TYPE_LIKE_ENTITY_TYPES:
                continue
            match = self._find_member_callable(
                graph, base_ent.file, f"{base_ent.name}.{member}"
            )
            if match is not None:
                return match
        return None

    def _resolve_enclosing_class_method(
        self,
        stub: "Entity",
        graph: "GraphBackend",
        lang_hint: str | None,
    ) -> "tuple[SymbolInfo, str] | None":
        """T34: intra-class `self.<name>` resolution.

        receiver_var == 'self' and the reference is a direct call/attr of
        shape `self.<name>` (single dot — chains like `self.logger.warning`
        stay pending; the deep-receiver guard owns those). The member is
        looked up on the enclosing class's own file, then along the class's
        INHERITS chain (MRO) when the graph carries base-class edges.

        Returns `(SymbolInfo, 'enclosing_class_method')` or None.
        """
        if lang_hint != "python":
            return None
        target_name = stub.metadata.get("target_name") or ""
        if not target_name.startswith("self.") or target_name.count(".") != 1:
            return None
        member = target_name[len("self."):]
        if not _PY_IDENTIFIER_RE.fullmatch(member):
            return None
        class_ent = self._enclosing_class_entity(stub, graph)
        if class_ent is None:
            return None
        match = self._find_member_callable(
            graph, class_ent.file, f"{class_ent.name}.{member}",
        )
        if match is None:
            match = self._mro_member_lookup(graph, class_ent, member)
        if match is None:
            return None
        return (
            SymbolInfo(
                symbol_id=match.id,
                symbol_type=match.type.value,
                scope_path=match.file,
                is_external=False,
            ),
            "enclosing_class_method",
        )

    def _module_entity_for_dotted(
        self,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        mod_map: dict[str, "Entity"],
        dotted: str,
    ) -> "Entity | None":
        """The MODULE entity for a first-party dotted module path, or None.

        Registered dotted module paths resolve through the symbol table;
        single-segment roots (`batho` from `batho/__init__.py`) never
        register (len(parts) > 1 guard) and fall back to the module-entity
        map by file path. Nothing is minted — an unresolvable prefix means
        the reference stays pending.
        """
        info = scope_manager.resolve_symbol_strict(dotted)
        if info is not None and not getattr(info, "is_external", False):
            ent = graph.get_entity(info.symbol_id)
            if ent is not None and ent.type == EntityType.MODULE:
                return ent
        rel_base = dotted.replace(".", "/")
        for cand in (rel_base + ".py", rel_base + ".pyi", rel_base + "/__init__.py"):
            ent = mod_map.get(cand)
            if ent is not None:
                return ent
        return None

    def _submodule_entity(
        self,
        mod_map: dict[str, "Entity"],
        cur_mod: "Entity",
        segment: str,
    ) -> "Entity | None":
        """The MODULE entity for `segment` as a submodule of cur_mod's file."""
        cur_rel = self._norm_rel_path(getattr(cur_mod, "file", "") or "")
        if not cur_rel or "/" not in cur_rel:
            return None
        base_dir = cur_rel.rsplit("/", 1)[0]
        for cand in (
            f"{base_dir}/{segment}.py",
            f"{base_dir}/{segment}.pyi",
            f"{base_dir}/{segment}/__init__.py",
        ):
            ent = mod_map.get(cand)
            if ent is not None:
                return ent
        return None

    def _resolve_module_attribute_bounded(
        self,
        stub: "Entity",
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None,
    ) -> "tuple[SymbolInfo, str] | None":
        """T34: module-bounded resolution of module-constant attribute reads.

        A pending `reads`/`imports` stub whose dotted target chain walks to
        a first-party module and whose trailing attribute has no entity in
        that module resolves to the module entity itself — a file-granularity
        dependency at 0.70, never a symbol-level fabrication. Absolute
        chains only (`batho.mcp.errors.CLIENT_ERROR`); relative-import
        chains are T33's tier and keep their own stricter contract. Chains
        deeper than one attribute walk module-by-module as far as the
        filesystem structure allows; a failed intermediate hop leaves the
        whole reference pending (no partial fabrication).

        Returns `(SymbolInfo, 'module_attribute_bounded')` or None; on
        success the trailing attribute is stashed in
        `self._stub_strategy_meta[stub.id]['bounded_attribute']` for the
        caller to merge into persisted metadata.
        """
        if lang_hint != "python":
            return None
        reference_type = (stub.metadata.get("reference_type") or "").lower()
        if reference_type:
            if reference_type not in ("reads", "imports"):
                return None
        else:
            # Hollow in-memory graphs drop reference_type from stub metadata
            # (pipeline hollow topology preserves only caller_scope/
            # target_name/receiver_var) — recover it from the incoming
            # edge's type. No incoming reads/imports edge → not a
            # module-attribute read; the reference stays pending.
            rel_types = {
                rel.type
                for rel in graph.get_rels_by_endpoint(stub.id)
                if rel.target_id == stub.id
            }
            if not (rel_types & _BOUNDED_REL_TYPES):
                return None
        target_name = stub.metadata.get("target_name") or ""
        if not target_name or target_name.startswith(".") or "." not in target_name:
            return None
        parts = target_name.split(".")
        if not all(_PY_IDENTIFIER_RE.fullmatch(p) for p in parts):
            return None
        mod_map = self._module_entity_map(graph)
        cur_mod: Entity | None = None
        tail: list[str] = []
        for k in range(len(parts) - 1, 0, -1):
            mod_ent = self._module_entity_for_dotted(
                graph, scope_manager, mod_map, ".".join(parts[:k]),
            )
            if mod_ent is None:
                continue
            candidate: Entity | None = mod_ent
            candidate_tail = parts[k:]
            for segment in candidate_tail[:-1]:
                nxt = self._submodule_entity(mod_map, candidate, segment)
                if nxt is None:
                    candidate = None
                    break
                candidate = nxt
            if candidate is None:
                continue
            attr = candidate_tail[-1]
            if self._module_has_named_member(graph, candidate, attr):
                # The attribute exists as an entity — bounded would coarsen
                # a real member; the reference stays pending instead.
                return None
            cur_mod = candidate
            tail = candidate_tail
            break
        if cur_mod is None:
            return None
        if tail:
            self._stub_strategy_meta[stub.id] = {
                "bounded_attribute": ".".join(tail),
            }
        return (
            SymbolInfo(
                symbol_id=cur_mod.id,
                symbol_type=cur_mod.type.value,
                scope_path=cur_mod.file,
                is_external=False,
            ),
            "module_attribute_bounded",
        )

    def _resolve_stub_with_candidates(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        _siblings_by_scope: "dict[str, list[Entity]] | None" = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> tuple[Any, str, list[tuple[Any, str]]]:
        """Run the full resolution pipeline once, collecting all candidates.

        This merges the primary resolution and ambiguity detection into a single
        pass: the first successful strategy becomes the primary (matching
        _resolve_single_stub's priority order), and all other distinct targets
        are collected as candidates for ambiguity analysis (T08).

        Returns:
            (primary_info, primary_strategy, all_candidates) where
            all_candidates is a list of (info, strategy) pairs including
            the primary. primary_info is None if unresolved.
        """
        target_name = stub.metadata.get("target_name")
        if not target_name:
            return None, "unresolved", []

        caller_scope = stub.metadata.get("caller_scope")
        lang_hint = self._lang_hint_for_stub(stub)
        all_candidates: list[tuple[Any, str]] = []
        seen_ids: set[str] = set()
        primary_info = None
        primary_strategy = "unresolved"
        exact_ambiguity_candidates: list[Any] = []

        def _try(info, strat):
            """Record a candidate. Sets primary on first success."""
            nonlocal primary_info, primary_strategy
            if not info:
                return
            if getattr(info, "is_ambiguous", False):
                return
            # A contextual stub is a reference-site record, never a
            # resolution target: registering one as a candidate lets
            # exact_match resolve stubs to stubs (or to themselves).
            if info.symbol_id.startswith("unresolved:"):
                return
            if info.symbol_id == stub.id:
                return
            if getattr(info, "is_heuristic", False) and strat == "exact_match":
                strat = "external_prefix"
            if info.symbol_id not in seen_ids:
                seen_ids.add(info.symbol_id)
                all_candidates.append((info, strat))
                if primary_info is None:
                    primary_info = info
                    primary_strategy = strat

        stub_file = getattr(stub, "file", "") or ""
        # Module symbols register under repo-relative dotted paths, so the
        # importer's file path must be normalized to repo-relative first —
        # stub.file is absolute on most builds. `self._root` is resolved
        # once at __init__ (loop-invariant) and `sf.resolve()` costs a
        # realpath syscall per distinct path, so the normalized form is
        # cached per raw path rather than recomputed per stub.
        if stub_file:
            if stub_file not in self._stub_file_norm:
                norm = stub_file
                sf = Path(stub_file)
                if sf.is_absolute() and self._root is not None:
                    try:
                        norm = sf.resolve().relative_to(self._root).as_posix()
                    except (ValueError, OSError):
                        norm = sf.as_posix().lstrip("/")
                self._stub_file_norm[stub_file] = norm
            stub_file = self._stub_file_norm[stub_file]

        # 0. Crate-scoped rewrite — `crate.<tail>` (the dot-normalized
        # `crate::` ref) is crate-root-relative, but the literal `crate.`
        # alias space is ONE global namespace: in a multi-crate workspace
        # same-named modules collide last-write-wins. The caller's own
        # crate spelling (the `<crate>/src` layout prefix on its file path)
        # is tried BEFORE the shared space so `crate::` edges stay
        # crate-local.
        if target_name.startswith("crate.") and stub_file:
            fparts = stub_file.split("/")
            if "src" in fparts[:-1]:
                base = ".".join(fparts[: fparts.index("src") + 1])
                _try(
                    scope_manager.resolve_symbol_strict(
                        f"{base}.{target_name[6:]}", lang_hint
                    ),
                    "scope_qualified",
                )

        # 1. Try resolving target_name directly — strict exact match only.
        # dotpath's external-prefix synthesis must not run at this step: it
        # would fabricate an external ghost as primary before first-party
        # package-alias resolution (1a) can reach the real local entity.
        _exact_info = scope_manager.resolve_symbol_strict(target_name, lang_hint)
        if _exact_info is not None and getattr(_exact_info, "is_ambiguous", False):
            # Preserve the full collision set; only an evidence-bearing
            # strategy (package_alias/import/scope/method) may pick one.
            # If none does, emit explicit ambiguity below — never an
            # insertion-order exact winner (ARCH-GRAPH-010).
            if hasattr(scope_manager, "resolve_symbol_candidates"):
                exact_ambiguity_candidates = list(
                    scope_manager.resolve_symbol_candidates(target_name, lang_hint)
                )
            else:
                exact_ambiguity_candidates = []
        else:
            _try(_exact_info, "exact_match")

        # 1a. Package-alias: align import-path refs against file-path-registered
        # modules (marker-chain/manifest evidence + suffix matching), so
        # `app.services.x.Y` finds `backend/app/services/x.py::Y` and tsconfig
        # alias refs like `@/lib/z.W` reach `src/lib/z` — first-party before
        # any external-prefix synthesis can claim the target.
        alias_info = self._resolve_package_alias(target_name, scope_manager, lang_hint)
        if alias_info is not None:
            _try(alias_info, "package_alias")

        # 1a-ext. External-prefix synthesis — deliberately AFTER first-party
        # strategies so a fabricated external can never keep primary over a
        # real local entity. dotpath re-runs the exact match internally;
        # seen_ids dedupes when 1 already found it.
        _try(
            scope_manager.resolve_symbol_dotpath(target_name, lang_hint),
            "external_prefix",
        )

        # 1b. Stdlib-prefix fast-path
        if "." in target_name:
            first_segment = target_name.split(".")[0]
            if first_segment in _STDLIB_MODULE_PREFIXES or first_segment.startswith("std::"):
                _try(scope_manager.resolve_symbol_dotpath(first_segment, lang_hint), "stdlib_method")

        # 1c. Receiver-type-aware method resolution — the tier key varies with
        # the inference source (receiver_param 0.90 / receiver_assignment 0.75
        # / receiver_type 0.65, per T1 spec).
        method_res = self._resolve_method_call_with_tier(
            stub, graph, scope_manager, lang_hint,
            _file_param_type_cache, _assigned_by_scope_var,
        )
        if method_res is not None:
            _try(*method_res)

        # 1c-self. T34: intra-class `self.<name>` calls — the enclosing class
        # is recovered from the caller entity's parent chain, the member is
        # scanned on the class's own file, then along the INHERITS chain
        # (MRO). Strictly additive: fires only when the receiver-typing tiers
        # above found nothing, so existing receiver_* strategies are never
        # shadowed (a direct-scope tier is stronger evidence than the
        # 0.65 receiver_type fallback it replaces only on the gap it fills).
        if primary_info is None:
            self_res = self._resolve_enclosing_class_method(stub, graph, lang_hint)
            if self_res is not None:
                _try(*self_res)

        # 2. Try building qualified path from parent stubs
        for parent_id in sorted(graph.neighbors(stub.id, "in")):
            source_ent = graph.get_entity(parent_id)
            if source_ent and source_ent.is_contextual_stub:
                parent_name = source_ent.metadata.get("target_name")
                if parent_name:
                    full_path = f"{parent_name}.{target_name}"
                    _try(scope_manager.resolve_symbol_dotpath(full_path, lang_hint), "parent_chain")

        # 2b. Sibling-module join — attribute refs like `pydantic.Field(...)`
        # emit sibling stubs ("pydantic" + "Field") under the same caller_scope
        # with no stub->stub edge, so parent_chain cannot reach them. Join each
        # sibling's target_name with this leaf and try the qualified path; only
        # joins that hit a registered symbol resolve (the export table is the
        # false-positive guard). Strict resolution is required here —
        # resolve_symbol_dotpath synthesizes member ids under external module
        # prefixes without checking the export table, which would fabricate
        # `structlog/foo`-style edges for any unresolved bare name co-scoped
        # with a module import.
        if "." not in target_name and caller_scope and _siblings_by_scope:
            for sib in sorted(
                _siblings_by_scope.get(caller_scope, ()), key=lambda ent: ent.id
            ):
                if sib.id == stub.id:
                    continue
                sib_tn = sib.metadata.get("target_name")
                if not sib_tn:
                    continue
                # Guard: only join when the sibling is a module/namespace —
                # a sibling that resolves to a class/function (id not ending
                # in "/") would produce bogus member-of-class targets like
                # ".../BaseModel().Field". Unregistered siblings (project
                # module paths) stay eligible — their joined path can still
                # exact-match a registered qualified project symbol.
                sib_info = scope_manager.resolve_symbol(sib_tn, lang_hint)
                if sib_info is not None and not sib_info.symbol_id.endswith("/"):
                    continue
                _try(
                    scope_manager.resolve_symbol_strict(f"{sib_tn}.{target_name}", lang_hint),
                    "sibling_module",
                )

        # 3a. T12: importer-relative specifiers — './x', '../x', '/x' address
        # files, so join against the stub's real file directory (stub.file),
        # not the caller-scope entity path (whose tail segment is an entity,
        # not a directory). Leading '/' is repo-root-relative (bundler
        # convention); '../' collapses via normpath — paths escaping root
        # yield no candidate (a bare-name fallback could fabricate an edge).
        if target_name.startswith(("./", "../", "/")) and not target_name.startswith("//"):
            if target_name.startswith("/"):
                qualified_try = target_name.lstrip("/")
            elif stub_file:
                if "/" in stub_file:
                    qualified_try = posixpath.normpath(
                        f"{stub_file.rsplit('/', 1)[0]}/{target_name}"
                    )
                else:
                    # Root-level importer — the specifier itself is already
                    # root-relative, and `../` escapes the root outright
                    # (rsplit on a slash-less name would treat the filename
                    # as its own dir and mask the escape).
                    qualified_try = posixpath.normpath(target_name)
                # Root-escaping specifiers produce no candidate — the old
                # `lstrip("./")` fallback stripped ALL leading dots into a
                # bare-name lookup that could hit an unrelated registered
                # symbol, fabricating an IMPORTS edge.
                if qualified_try == ".." or qualified_try.startswith("../"):
                    qualified_try = ""
            else:
                qualified_try = ""
            if qualified_try:
                info = scope_manager.resolve_symbol_strict(qualified_try, lang_hint)
                if not info:
                    info = scope_manager.resolve_symbol_strict(
                        qualified_try.replace('/', '.'), lang_hint)
                if not info and '-' in qualified_try:
                    # Module ids are snake_cased — 'spatial-collision.ts'
                    # registers as 'spatial_collision'.
                    info = scope_manager.resolve_symbol_strict(
                        qualified_try.replace('-', '_'), lang_hint)
                if not info and '.' in qualified_try.rsplit('/', 1)[-1]:
                    # Specifier may carry an explicit extension ('./x.ts')
                    # while modules register under the stem.
                    info = scope_manager.resolve_symbol_strict(
                        qualified_try.rsplit('.', 1)[0], lang_hint)
                _try(info, "relative_path")

        # 3a-py. T33: Python dotted-relative imports — `from .writer import
        # read_ipc_table` captures target_name '.writer.read_ipc_table'.
        # Leading dots address the importer's package chain (PEP 328: one dot
        # = the current package, two the parent); ascents are bounded at the
        # top-level package by the package-roots machinery, module/member
        # split tries the longest module prefix that is a tracked file, and
        # the member must name an entity anchored in that module's file.
        # Same `relative_path` tier and confidence as the JS specifier path
        # above, gated on the Python-first-party shape so the JS path is
        # untouched.
        if primary_info is None:
            py_rel_res = self._resolve_python_relative_import(
                graph, target_name, stub_file, lang_hint,
            )
            if py_rel_res is not None:
                _try(*py_rel_res)

        # 3. Caller-scope qualified path — prefer the stub's real file dir
        # (stub.file): caller_scope paths are '<module>/<Entity>' shaped, so
        # a rsplit-derived 'parent dir' can land one level too deep inside the
        # module segment.
        dirs_to_try: list[str] = []
        if stub_file and '/' in stub_file:
            dirs_to_try.append(stub_file.rsplit('/', 1)[0])
        if caller_scope:
            parts = caller_scope.split()
            scope_path = parts[4] if len(parts) >= 5 else caller_scope
            base_path = scope_path.split('#')[0].split('(')[0]
            if '/' in base_path:
                scope_dir = base_path.rsplit('/', 1)[0]
                if scope_dir not in dirs_to_try:
                    dirs_to_try.append(scope_dir)
        for parent_dir in dirs_to_try:
            qualified_try = f"{parent_dir}/{target_name}"
            info = scope_manager.resolve_symbol_strict(qualified_try, lang_hint)
            if not info:
                info = scope_manager.resolve_symbol_strict(
                    qualified_try.replace('/', '.'), lang_hint)
            _try(info, "scope_qualified")

        # 3b. T34: module-bounded attribute reads — `batho.mcp.errors.CLIENT_ERROR`
        # where the dotted chain walks to a first-party module and the
        # trailing attribute has no symbol-level entity: resolve the read to
        # the module entity (file-granularity dependency, 0.70) and preserve
        # the attribute name in `bounded_attribute` provenance so a future
        # constant-extraction pass can re-refine these resolutions.
        if primary_info is None:
            bounded_res = self._resolve_module_attribute_bounded(
                stub, graph, scope_manager, lang_hint,
            )
            if bounded_res is not None:
                _try(*bounded_res)

        if primary_info is None and exact_ambiguity_candidates:
            ordered = sorted(
                exact_ambiguity_candidates,
                key=lambda info: (info.symbol_id, info.symbol_type),
            )
            return (
                ordered[0],
                "ambiguous",
                [(info, "ambiguous") for info in ordered],
            )
        if primary_info is None:
            return None, "unresolved", all_candidates
        if (
            getattr(primary_info, "is_heuristic", False)
            and getattr(primary_info, "is_external", False)
            and not getattr(primary_info, "is_ambiguous", False)
        ):
            _register_synthesized_external(
                graph, scope_manager, primary_info, target_name
            )
            extra = self._stub_strategy_meta.setdefault(stub.id, {})
            extra["external_unverified"] = True
        return primary_info, primary_strategy, all_candidates

    def _resolve_single_stub(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
    ) -> tuple[Any, str]:
        """Resolve a single stub using the full resolution pipeline.

        Thin wrapper around _resolve_stub_with_candidates that returns only
        the primary result. Kept for backward compatibility with tests and
        callers that don't need ambiguity candidates.

        Returns:
            (resolved_info, strategy) — resolved_info is the ResolvedInfo
            object from the scope manager, or None if unresolved. strategy
            is the resolution strategy string used for confidence scoring.
        """
        primary_info, primary_strategy, _ = self._resolve_stub_with_candidates(
            stub, graph, scope_manager
        )
        # Back-compat wrapper: no metadata channel here — discard any
        # strategy provenance so it cannot leak into a later stub's merge.
        self._stub_strategy_meta.pop(stub.id, None)
        return primary_info, primary_strategy

    def _check_ambiguity(
        self,
        resolved_info: Any,
        strategy: str,
        all_candidates: list[tuple[Any, str]],
    ) -> tuple[float, dict[str, Any]]:
        """Check if a resolution is ambiguous (multiple equally-plausible candidates).

        Takes pre-computed candidates from _resolve_stub_with_candidates,
        making this a cheap set-difference — no re-resolution needed.

        Returns (confidence, metadata_updates) — if ambiguous, confidence is 0.5
        and metadata includes ambiguous=True and ambiguous_candidates list.
        If not ambiguous, returns the original strategy confidence and empty metadata.

        Tie-break convention: the "primary" resolution is always the first
        strategy that succeeds in the pipeline's priority order
        (exact_match > package_alias > external_prefix > stdlib_method >
        receiver_param > receiver_assignment > receiver_type >
        enclosing_class_method > parent_chain >
        sibling_module > relative_path > scope_qualified >
        module_attribute_bounded). If a later
        strategy also resolves to a different target, the edge is marked
        ambiguous but the primary target is kept as the resolved target.
        This is deterministic — the same input always produces the same
        primary and the same ambiguous_candidates list.
        """
        # Filter to distinct target IDs different from the primary resolution.
        # Exclude external symbols — they are synthesized from module prefix
        # matches and don't represent real ambiguity.
        other_candidates = [
            (info, strat) for info, strat in all_candidates
            if info.symbol_id != resolved_info.symbol_id
            and not getattr(info, "is_external", False)
        ]

        if len(other_candidates) == 0:
            # Single candidate — not ambiguous. Unverified external-prefix
            # synthesis is capped at the external_prefix tier regardless of
            # which tier synthesised the member (ARCH-GRAPH-001).
            conf_map = self._resolution_confidence_map()
            confidence = conf_map.get(strategy, 0.5)
            if getattr(resolved_info, "is_heuristic", False):
                confidence = min(confidence, conf_map["external_prefix"])
            return confidence, {}

        # Multiple candidates — explicit ambiguity with deterministic sorted
        # candidate ids (insertion/registration order never leaks).
        unique_ids = sorted(
            {resolved_info.symbol_id}
            | {info.symbol_id for info, _ in other_candidates}
        )
        return self._resolution_confidence_map()["ambiguous"], {
            "ambiguous": True,
            "ambiguous_candidates": unique_ids,
        }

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
            resolved or is not a contextual stub.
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

        # Lazy-path parity: Source-4b/5 and the sibling-module join need the
        # same per-build maps the batch pass constructs — build them once per
        # graph (keyed by identity; holding the graph ref keeps the id valid)
        # and reuse across on-demand calls.
        maps_key = id(graph)
        maps = getattr(self, "_lazy_resolution_maps", None)
        if maps is None or maps[0] != maps_key:
            _file_param_type_cache: dict[str, dict[str, str]] = {}
            _assigned_by_scope_var: dict[
                tuple[str, str], list[tuple[int | None, str, str | None]]
            ] = defaultdict(list)
            siblings_by_scope: dict[str, list[Entity]] = defaultdict(list)
            for rel in graph.relationships:
                _md = rel.metadata or {}
                _bound = _md.get("assigned_to")
                if _bound and rel.source_id:
                    _assigned_by_scope_var[(rel.source_id, _bound)].append(
                        (_md.get("line_number"), rel.target_id, _md.get("assigned_inner"))
                    )
            for etype in (EntityType.EXTERNAL_SYMBOL, EntityType.UNRESOLVED):
                for s in sorted(
                    graph.entities_by_type(etype), key=lambda ent: ent.id
                ):
                    if s.is_contextual_stub:
                        sib_scope = s.metadata.get("caller_scope")
                        if sib_scope:
                            siblings_by_scope[sib_scope].append(s)
            self._lazy_resolution_maps = (
                maps_key, _file_param_type_cache, _assigned_by_scope_var,
                siblings_by_scope,
            )
        else:
            _, _file_param_type_cache, _assigned_by_scope_var, siblings_by_scope = maps

        # Run resolution pipeline for this single stub (collects candidates
        # for ambiguity detection in a single pass — no re-resolution)
        resolved_info, strategy, all_candidates = self._resolve_stub_with_candidates(
            stub, graph, scope_manager,
            siblings_by_scope, _file_param_type_cache, _assigned_by_scope_var,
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
            updated_meta["resolution_confidence"] = self._resolution_confidence_map().get(strategy, 0.5)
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
        cached = getattr(self, "_cached_resolution_confidence", None)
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
        self._cached_resolution_confidence = resolved
        return resolved

    def _prunable_methods_set(self) -> frozenset[str]:
        """T18: prunable method names — plugin policy data when a host is
        active, else the engine constant (byte-identical mirror)."""
        cached = getattr(self, "_cached_prunable_methods", None)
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
        self._cached_prunable_methods = resolved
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

    def build_graph(
        self,
        root: str,
        extractor: ASTExtractor | None = None,
        extensions: list[str] | None = None,
        max_workers: int = 0,
        max_file_size_kb: int | None = None,
        verbose: bool = False,
        metrics_callback: Callable[[str, Dict[str, Any]], None] | None = None,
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

        When *file_list* is provided, only those specific files are indexed
        (skipping the directory walk). This is used by incremental patch operations.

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
            lazy_stub_resolution: When True, skip upfront stub resolution.
                       Stubs remain in "pending" state and can be resolved
                       on-demand via resolve_stub_on_demand(). This implements
                       the rust-analyzer/Pyright on-demand pattern for large
                       repos where indexing speed matters more than upfront
                       completeness. Default: False (eager resolution).
            progress_callback: Optional parent-process sink invoked once per
                       completed file result during extraction (for progress bars).
                       Never invoked from worker processes.
            progress_discovered_callback: Optional sink invoked once with the
                       number of discovered candidate files, after the directory
                       walk / file-list filtering completes.

        Returns:
            Populated graph (compacted ArrowGraph when backend="arrow").

        Raises:
            ValueError: If input parameters are invalid.
            OSError: If root directory doesn't exist or isn't accessible.
        """
        # Input validation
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
            plugin_host
            if plugin_host is not None and getattr(plugin_host, "plugin_ids", None)
            else None
        )
        try:
            from batho_plugin.runtime import set_active_plugin_host

            set_active_plugin_host(self._plugin_host)
        except Exception as exc:
            self.logger.warning(
                "plugin_host_bind_failed", error=str(exc)
            )
        # T15: cache-variant plugin component, computed once per build_graph
        # (host is fixed for the run; gated by plugins.fingerprint_in_cache).
        self._plugin_cache_fingerprint = ""
        if self._plugin_host is not None:
            try:
                plugins_cfg = get_config_cached().get("plugins", {}) or {}
                if plugins_cfg.get("fingerprint_in_cache", True):
                    from batho_plugin.fingerprint import fingerprint_from_host

                    self._plugin_cache_fingerprint = fingerprint_from_host(
                        self._plugin_host
                    )
            except Exception as exc:
                self.logger.warning(
                    "plugin_fingerprint_failed", error=str(exc)
                )
        if not root_path.is_dir():
            raise OSError(f"Root path is not a directory: {root_path}")

        # Fresh package-root/manifest evidence per pass, BEFORE extraction
        # consumes it: the module-level caches in package_roots are keyed
        # process-wide, so a previous build_graph/set_active_root for a
        # different root would otherwise leak stale roots into this run.
        reset_package_root_caches()

        if max_file_size_kb is not None and (
            not isinstance(max_file_size_kb, (int, float)) or max_file_size_kb <= 0
        ):
            raise ValueError("max_file_size_kb must be a positive number or None")

        if max_workers < 0:
            raise ValueError("max_workers must be non-negative")

        if extensions is not None:
            if not isinstance(extensions, list) or not all(
                isinstance(ext, str) for ext in extensions
            ):
                raise ValueError("extensions must be a list of strings or None")

        # Load config early so memory thresholds and worker caps are config-driven
        cfg = get_config_cached()
        memory_cfg = cfg.get("memory", {})
        warning_threshold_mb = float(memory_cfg.get("warning_threshold_mb", 800.0))
        critical_threshold_mb = float(memory_cfg.get("critical_threshold_mb", 1500.0))
        rss_flush_threshold_mb = float(memory_cfg.get("rss_flush_threshold_mb", 1000.0))
        max_per_worker_mb = float(memory_cfg.get("max_per_worker_mb", 150.0))

        # Use memory monitoring for the entire indexing pipeline
        actual_workers: int = 1
        with memory_monitor(
            "build_graph",
            warning_threshold_mb=warning_threshold_mb,
            critical_threshold_mb=critical_threshold_mb,
        ) as monitor:
            from batho.modules.extraction.submodules.parser_factory.detector import default_detector
            from batho.modules.extraction.submodules.parser_factory.registry import get_extractor as _registry_get_extractor
            configured_max_file_size_kb = (
                max_file_size_kb
                if max_file_size_kb is not None
                else cfg["indexer"]["max_file_size_kb"]
            )
            configured_max_workers = (
                max_workers if max_workers > 0 else cfg["indexer"].get("max_workers", 0)
            )
            max_indexed_files_cap: Optional[int] = cfg["indexer"].get("max_indexed_files")
            fail_on_warning = cfg["indexer"].get("fail_on_warning", False)
            strict_mode = cfg["indexer"].get("strict", False)
            ext_set: set[str] | None = (
                {e if e.startswith(".") else f".{e}" for e in extensions}
                if extensions is not None
                else None
            )

            # Load BSG configuration for ignore settings
            bsg_cfg = cfg.get("bsg", {})
            if ast_cache_enabled is not None:
                bsg_cfg = dict(bsg_cfg)
                cache_cfg = dict(bsg_cfg.get("cache", {}))
                cache_cfg["enabled"] = bool(ast_cache_enabled)
                bsg_cfg["cache"] = cache_cfg
            bsg_cache_cfg = bsg_cfg.get("cache", {})
            # Extract bidirectional gap configuration
            bidirectional_cfg = bsg_cfg.get("bidirectional", {})
            include_gaps_cfg = bool(bidirectional_cfg.get("include_gaps", False))
            include_gaps_flag = (
                include_gaps_cfg if include_gaps is None else bool(include_gaps)
            )
            # Set parsing config for all extractors
            from batho.modules.extraction.submodules.parser_factory.registry import set_parsing_config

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

            # --- Collect files to process ---
            candidates: list[tuple[Path, str]] = []  # (path, rel_str)
            self._unindexed_files = []

            if file_list:
                # Use specific file list (incremental patch mode)
                for file_path_str in file_list:
                    file_path = Path(file_path_str).resolve()
                    if not file_path.is_file():
                        continue
                    # Check ignore patterns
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
                skipped_paths: list[Path] = []
                for dirpath, dirnames, filenames in walk_ignored_filtered(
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
                    _relative_path_key(item[0], item[1], root_path),
                    item[1],
                )
            )
            if max_indexed_files_cap:
                candidates = candidates[:max_indexed_files_cap]
            self._unindexed_files.sort(key=lambda item: (item[1], item[0]))

            # T3: hygiene visibility — report how many paths the built-in
            # default patterns vs user/gitignore patterns filtered out, so
            # users can see the default hygiene layer working.
            if not file_list and skipped_paths:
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
                    # Defaults off — re-check against the spec that actually
                    # skipped these paths (user/gitignore patterns only).
                    # Attributing every skip to defaults would invert the
                    # breakdown for the exact config it diagnoses; hidden-file
                    # skips correctly land in the defaults bucket either way.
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
                seen_lower = {}
                for file_path, rel in candidates:
                    rel_lower = rel.lower()
                    if rel_lower in seen_lower:
                        msg = f"Case-insensitive path collision detected: '{rel}' collides with '{seen_lower[rel_lower]}'."
                        self.logger.warning("path_case_collision", warning=msg)
                        if not hasattr(self, "warnings"):
                            self.warnings = []
                        self.warnings.append(msg)
                    else:
                        seen_lower[rel_lower] = rel

            if progress_discovered_callback is not None:
                try:
                    progress_discovered_callback(len(candidates))
                except Exception:
                    pass

            if verbose:
                self.logger.info(
                    "index_candidates_discovered",
                    candidates=len(candidates),
                )

            # --- Parallel extraction (single pass: cache skips parse) ---
            if configured_max_workers > 0:
                actual_workers = configured_max_workers
            else:
                cpu_count = os.cpu_count() or 4
                worker_cap = min(32, cpu_count * 2)
                file_count = len(candidates)
                if file_count <= 50:
                    actual_workers = min(4, worker_cap)
                elif file_count <= 200:
                    actual_workers = min(8, worker_cap)
                elif file_count <= 1000:
                    actual_workers = min(16, worker_cap)
                else:
                    actual_workers = worker_cap
                actual_workers = min(actual_workers, max(1, file_count))

            # Cap by available RAM using configured per-worker footprint
            actual_workers = cap_workers_by_ram(actual_workers, max_per_worker_mb)
            self.logger.info(
                "indexer_workers_selected",
                workers=actual_workers,
                configured_max=configured_max_workers,
                max_per_worker_mb=max_per_worker_mb,
            )

            errors = 0

            # Check memory usage after operation and cleanup if needed
            if monitor and hasattr(monitor, "get_memory_stats"):
                final_stats = monitor.get_memory_stats()
                if final_stats.rss_mb > rss_flush_threshold_mb:  # If memory usage is high
                    gc_result = batho.utils.memory_monitor.force_garbage_collection()
                    self.logger.info(
                        "memory_cleanup_performed",
                        memory_before_mb=f"{final_stats.rss_mb:.1f}",
                        objects_freed=gc_result.get("objects_freed", 0),
                    )

            def _handle_file_error(
                filepath: str, error: Exception, error_type: str = "parse"
            ) -> None:
                """Centralized error handling for file processing failures."""
                error_context = {
                    "filepath": filepath,
                    "error": str(error),
                    "error_type": error_type,
                }

                if error_type == "parse":
                    self.logger.warning("file_parse_failed", **error_context)
                elif error_type == "graph_update":
                    self.logger.error("graph_update_failed", **error_context)
                elif error_type == "future_processing":
                    self.logger.error("future_processing_failed", **error_context)
                else:
                    self.logger.error("file_processing_failed", **error_context)

            files_parsed = 0
            files_skipped = 0
            files_cached = 0
            start_ts = os.times().elapsed if hasattr(os, "times") else 0.0

            # --- Graph backend selection (in-memory vs arrow) ---
            from batho.modules.graph.builder.factory import (
                AVG_ENTITIES_PER_FILE,
                create_graph,
                resolve_graph_backend,
            )

            backend_cfg = cfg.get("graph", {}).get("backend", {})
            from batho.core.config.models import GraphBackendConfig as _GBC

            _gbd = _GBC()  # single source of truth for backend defaults
            configured_backend = graph_backend or backend_cfg.get("backend", _gbd.backend)
            estimated_entities = len(candidates) * AVG_ENTITIES_PER_FILE
            resolved_backend = resolve_graph_backend(
                configured_backend,
                len(candidates),
                estimated_entities,
                backend_cfg.get("auto_threshold_files", _gbd.auto_threshold_files),
                backend_cfg.get("auto_threshold_entities", _gbd.auto_threshold_entities),
            )
            self.logger.info(
                "graph_backend_selected",
                backend=resolved_backend,
                candidates=len(candidates),
                estimated_entities=estimated_entities,
                configured=configured_backend,
            )

            staging_dir: Path | None = None
            if resolved_backend == "arrow":
                # Containment: arrow_staging_dir comes from the indexed repo's
                # config/env — it must stay under <root>/.batho (absolute
                # paths and ".." escapes are rejected) because close() removes
                # staging artifacts at the end of the build.
                from batho.utils.path_sanitizer import PathSecurityError

                staging_cfg = backend_cfg.get("arrow_staging_dir", _gbd.arrow_staging_dir)
                staging_dir = (root_path / staging_cfg).resolve()
                batho_root = (root_path / ".batho").resolve()
                if staging_dir != batho_root and batho_root not in staging_dir.parents:
                    raise PathSecurityError(
                        f"graph.backend.arrow_staging_dir escapes {batho_root}: {staging_cfg!r}"
                    )
                # Preflight: fall back to in-memory when the staging area is
                # not writable (read-only mounts) instead of failing the build.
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

            def _materialize_graph(
                results: list[tuple[str, list[Entity], list[Relationship], bool]]
            ) -> tuple[InMemoryGraph, int, int, int, int]:
                built_graph = InMemoryGraph()
                parsed = 0
                cached = 0
                skipped = 0
                local_errors = 0
                total = len(results)
                progress_interval = 0
                if total >= 1000:
                    progress_interval = max(200, total // 10)

                for index, (filepath, entities, relationships, cached_hit) in enumerate(
                    results, start=1
                ):
                    try:
                        built_graph.add_entities_batch(entities)
                        built_graph.add_relationships_batch(relationships)
                        parsed += 1
                        if cached_hit:
                            cached += 1
                        if progress_interval and index % progress_interval == 0:
                            self.logger.info(
                                "graph_materialize_progress",
                                processed=index,
                                total=total,
                                entities=len(built_graph.entities),
                                relationships=len(built_graph.relationships),
                            )
                    except Exception as graph_error:
                        _handle_file_error(filepath, graph_error, "graph_update")
                        local_errors += 1
                        skipped += 1
                return built_graph, parsed, cached, skipped, local_errors

            # --- SINGLE-PASS PARALLEL EXTRACTION & RESOLUTION ---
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
            self._precompiled_hashes: dict[str, str] = {}

            def on_result_extracted(res: tuple) -> None:
                if res is None:
                    return
                filepath = res[0]
                content_hash = res[1]
                rel_bytes = res[3]
                agent_blob = res[4]
                storage_blob = res[5]

                self._precompiled_hashes[filepath] = content_hash

                if write_callback is not None:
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
                    write_callback(file_rel, blob_data)

            self.logger.info("single_pass_extraction_started", candidates=len(candidates))
            bsg_cfg_payload = dict(bsg_cfg)
            bsg_cfg_payload["root_path"] = str(root_path)
            # Effective rules config incl. plugins.overrides -> plugins_overrides
            # so the worker rules load and rules_fingerprint match the serial
            # _bsg_rules path (previously the parallel path dropped overrides).
            from batho_plugin.rule_engine import effective_rules_config
            bsg_cfg_payload["rules"] = effective_rules_config(cfg)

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
            # Load effective rules once here and share them with the
            # extraction pipeline (workers included) — both paths need the
            # same ruleset + fingerprint, and re-running plugin discovery in
            # the pipeline doubled patch/build rule-load cost.
            preloaded_bsg_rules = self._bsg_rules()
            results, extract_errors, merged_audit = extract_and_emit_parallel(
                candidates,
                configured_max_file_size_kb,
                bsg_cfg_payload,
                package_dict=package_dict,
                package_map=package_map,
                index_id=index_id,
                include_gaps=include_gaps_flag,
                plugin_host=plugin_host,
                result_callback=on_result_extracted,
                ast_cache_dir=ast_cache_dir_str,
                progress_callback=progress_callback,
                preloaded_rules=preloaded_bsg_rules,
                preloaded_rules_fingerprint=self._bsg_rules_fingerprint,
            )
            errors += extract_errors
            results.sort(
                key=lambda result: (
                    _relative_path_key(Path(result[0]), result[0], root_path),
                    result[0],
                )
            )

            # Add failed or skipped candidates to unindexed files so they are tracked as opaque snapshots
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

            # Populate ScopeManager with all definition symbols from GlobalSymbolManifests
            scope_manager = ScopeManager()
            scope_entries: list[tuple[str, str, str, str]] = []
            for result in results:
                # New 8-tuple: (filepath, content_hash, hollow_bytes, rel_bytes, agent_blob, storage_blob, global_manifest, local_hits)
                filepath, content_hash, hollow_bytes, rel_bytes, agent_blob, storage_blob, global_manifest, _ = result
                for entry in global_manifest:
                    scope_entries.append(
                        (
                            entry["name"],
                            entry["id"],
                            entry["type"],
                            filepath,
                        )
                    )
            scope_manager.define_global_symbols_qualified_bulk(scope_entries)

            # Merge external (dependency) symbols into project scope
            if external_scope_manager is not None:
                merge_external_scope(scope_manager, external_scope_manager)

            # Materialize graph using hollow topology (no raw_content/raw_bytes)
            import msgpack
            import zstandard as zstd
            zstd_decompressor = zstd.ZstdDecompressor()

            total_rules_applied = 0
            total_entities_tagged = 0
            total_rules_loaded = 0
            # Per-rule match-eval timing aggregated across workers — feeds
            # run_artifacts.rule_stats.rule_perf for the enrich scorer.
            total_rule_perf: dict[str, dict[str, int]] = {}
            # Per-rule entity-hit counts aggregated across workers. Workers
            # count `bsg.rules` metadata before serialization because the
            # hollow in-memory graph below drops entity metadata — scanning
            # the graph here would always yield zero hits.
            total_rule_hits: dict[str, int] = {}
            total_rule_files: dict[str, int] = {}

            # Capture indexed file paths up front so `results` can be freed
            # incrementally during the materialization loop below.
            indexed_files = [result[0] for result in results]
            # Set now (not at the end of build_graph): _register_module_entities
            # runs mid-method and needs every indexed file, including files
            # that produced zero entities (e.g. empty-marker __init__.py).
            self._indexed_files = indexed_files

            for i in range(len(results)):
                result = results[i]
                results[i] = None  # free heavy blobs as soon as consumed
                try:
                    # New 8-tuple: (filepath, content_hash, hollow_bytes, rel_bytes, agent_blob, storage_blob, global_manifest, local_hits)
                    filepath, content_hash, hollow_bytes, rel_bytes, agent_blob, storage_blob, _, local_hits = result
                    total_rules_applied += local_hits.get("rules_applied", 0)
                    total_entities_tagged += local_hits.get("entities_tagged", 0)
                    if not total_rules_loaded:
                        total_rules_loaded = local_hits.get("rules_loaded", 0)
                    for _rn, _pr in (local_hits.get("rule_perf") or {}).items():
                        _acc = total_rule_perf.setdefault(
                            _rn, {"match_calls": 0, "total_ns": 0}
                        )
                        _acc["match_calls"] += int(_pr.get("match_calls") or 0)
                        _acc["total_ns"] += int(_pr.get("total_ns") or 0)
                    for _rn, _hits in (local_hits.get("rule_hits") or {}).items():
                        if _hits:
                            total_rule_hits[_rn] = (
                                total_rule_hits.get(_rn, 0) + int(_hits)
                            )
                            total_rule_files[_rn] = total_rule_files.get(_rn, 0) + 1

                    # Deserialize hollow topology (lightweight - not compressed)
                    hollow_topology = msgpack.unpackb(hollow_bytes)

                    # Add hollow entities to graph using model_construct (bypasses Pydantic validation)
                    for node in hollow_topology:
                        # Convert integer type to EntityType enum for proper comparison
                        # (worker stores e.type.value which is an integer)
                        node_type = node["type"]
                        if isinstance(node_type, int):
                            node_type = EntityType(node_type)

                        # Preserve stub resolution metadata if present
                        metadata = {"is_hollow": True}
                        if "caller_scope" in node:
                            metadata["caller_scope"] = node["caller_scope"]
                        if "target_name" in node:
                            metadata["target_name"] = node["target_name"]
                        if "receiver_var" in node:
                            metadata["receiver_var"] = node["receiver_var"]
                        if "receiver_aliases" in node:
                            # Receiver-typing layer: preserve the per-file
                            # `import x as y` alias map captured at stub
                            # creation — hollow reconstruction used to drop it,
                            # leaving `pa.array` stubs permanently pending.
                            metadata["receiver_aliases"] = node["receiver_aliases"]
                        # Restore hierarchy metadata for INHERITS/IMPLEMENTS
                        # derivation (e5b7c9d1).
                        for _hier_key in ("bases", "extends", "implements"):
                            if _hier_key in node:
                                metadata[_hier_key] = node[_hier_key]
                        # Restore export status carried through hollow topology
                        # so orphan pruning honors keep_exports (ARCH-GRAPH-011).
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
                            metadata=metadata
                        )
                        graph.add_entity(ent)

                    # Deserialize relationships
                    raw_rels = msgpack.unpackb(zstd_decompressor.decompress(rel_bytes))
                    relationships = [Relationship.from_dict(d) for d in raw_rels]
                    graph.add_relationships_batch(relationships)

                    files_parsed += 1
                except Exception as mat_error:
                    _handle_file_error(filepath, mat_error, "graph_materialize")
                    errors += 1
                    files_skipped += 1

            results.clear()  # release any remaining extraction buffers

            # Register all project-internal definitions as global symbols so
            # that stubs referencing project functions/classes/methods defined
            # in other files/scope can be resolved (rust-analyzer DefMap pattern).
            _t_project_symbols = time.monotonic()
            self._register_project_symbols(graph, scope_manager, root=root_path)
            project_symbol_ms = (time.monotonic() - _t_project_symbols) * 1000
            # Clear failed-lookup cache: new project symbols may resolve
            # stubs that previously failed during extraction.
            scope_manager.clear_failed_lookups()

            # Batch resolve contextual stubs using populated ScopeManager.
            # Phase 5: when lazy_stub_resolution=True, skip upfront resolution.
            _t_stub_res = time.monotonic()
            if symbol_resolution_enabled:
                stub_resolved_count, _ = self.resolve_contextual_stubs(
                    graph, scope_manager, lazy=lazy_stub_resolution,
                )
                stub_resolution_ms = (time.monotonic() - _t_stub_res) * 1000
            else:
                stub_resolved_count = 0
                stub_resolution_ms = 0.0
                self.logger.info(
                    "contextual_stub_resolution_skipped",
                    enabled=False,
                    lazy=lazy_stub_resolution,
                )

            # Materialize EXTERNAL_SYMBOL entities in the graph from the scope manager
            # (after stub resolution so only symbols actually used as resolution targets are kept)
            external_symbol_count = _materialize_external_symbols(graph, scope_manager)

            # Second stub resolution pass: now that EXTERNAL_SYMBOL entities exist
            # in the graph, stubs whose targets were just materialized can be
            # re-resolved. This catches stubs that reference stdlib/third-party
            # symbols which weren't in the graph during the first pass.
            # Skipped in lazy mode (on-demand resolution handles it).
            if (
                symbol_resolution_enabled
                and external_symbol_count > 0
                and not lazy_stub_resolution
            ):
                # Clear failed-lookup cache: newly materialized external symbols
                # may resolve stubs that failed in the first pass.
                scope_manager.clear_failed_lookups()
                _t_stub_res_2 = time.monotonic()
                second_resolved, _ = self.resolve_contextual_stubs(graph, scope_manager)
                stub_resolved_count += second_resolved
                # Add only the second pass's own duration to avoid double-counting
                # the first pass + materialization time (which is already in
                # stub_resolution_ms from line 2037).
                stub_resolution_ms += (time.monotonic() - _t_stub_res_2) * 1000

            derived_hierarchy_edges = self._derive_hierarchy_relations(graph)
            derived_overrides_edges = self._derive_override_edges(graph)
            derived_rationale_doc_edges = self._derive_rationale_doc_links(graph)

            # T35: ON_POST_RESOLVE — the engine-owned resolution pipeline is
            # complete; hook plugins may observe the resolved graph (no AST —
            # parent process, spec §4.1). Entities/relationships are shared
            # references: hooks may mutate entity metadata, never rels.
            # The ctx buffers are O(graph) to materialize — build them only
            # when a hook actually registered for the stage.
            if self._plugin_host is not None:
                try:
                    from batho_plugin import PluginContext, Stage

                    if self._plugin_host.has_stage_hooks(Stage.ON_POST_RESOLVE):
                        _graph_ctx = PluginContext(
                            file_path="",
                            root_path=root_path if root_path else Path("."),
                            entities=list(graph.entities.values()),
                            relationship_buffer=list(graph.relationships),
                        )
                        self._plugin_host.dispatch(
                            Stage.ON_POST_RESOLVE, _graph_ctx
                        )
                except Exception as exc:
                    self.logger.warning(
                        "plugin_post_resolve_failed", error=str(exc)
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
            # final graph state. The ctx is rebuilt (not the post-resolve
            # one) so relationship_buffer reflects overlay output, and only
            # when a hook registered for the stage.
            if self._plugin_host is not None:
                try:
                    from batho_plugin import PluginContext, Stage

                    if self._plugin_host.has_stage_hooks(Stage.ON_POST_BUILD):
                        _graph_ctx = PluginContext(
                            file_path="",
                            root_path=root_path if root_path else Path("."),
                            entities=list(graph.entities.values()),
                            relationship_buffer=list(graph.relationships),
                        )
                        self._plugin_host.dispatch(
                            Stage.ON_POST_BUILD, _graph_ctx
                        )
                except Exception as exc:
                    self.logger.warning(
                        "plugin_post_build_failed", error=str(exc)
                    )

            # Load and apply BSG rules
            rules_cfg = effective_rules_config(cfg)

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
                    "rules_loaded": total_rules_loaded,
                    "rules_applied": total_rules_applied,
                    "entities_updated": total_entities_tagged,
                    "security_audit": merged_audit,
                    "errors": [],
                }
            else:
                rule_stats = {
                    "enabled": bool(rules_cfg),
                    "rules_loaded": 0,
                    "rules_applied": 0,
                    "entities_updated": 0,
                    "security_audit": merged_audit,
                    "errors": [],
                }

            # T05 rule telemetry (rule-stats.v1): per-rule match counts for
            # this run, derived from entity `bsg.rules` metadata + joined back
            # to the loaded RuleDefinitions for plugin/severity/tags. The
            # orchestrator stamps run_kind and persists the payload into
            # run_artifacts.rule_stats_json; feeds the batho-calibrate score
            # script (T12). None when rules are disabled → column stays null.
            rules_payload: dict[str, Any] | None = None
            if rule_stats.get("enabled"):
                # per_rule rows are built from worker-aggregated hit counts
                # (same row shape as build_rule_telemetry, which the
                # plugins-apply path still uses on the metadata-carrying
                # artifact graph). Joining back to the loaded RuleDefinitions
                # restores plugin/severity/tags attribution.
                _loaded_rule_defs = {
                    r.rule_id: r for r in (self._bsg_rules() or [])
                }
                per_rule = [
                    {
                        "rule_id": _rn,
                        "rule": getattr(
                            _loaded_rule_defs.get(_rn), "name", _rn
                        ),
                        "plugin": getattr(
                            _loaded_rule_defs.get(_rn), "plugin", ""
                        ) or "",
                        "severity": getattr(
                            _loaded_rule_defs.get(_rn), "severity", ""
                        ) or "",
                        "entities_matched": _hits,
                        "files_touched": total_rule_files.get(_rn, 0),
                        "tags_emitted": sorted(
                            _loaded_rule_defs[_rn].actions.add_usn_tags
                        ) if _rn in _loaded_rule_defs else [],
                    }
                    for _rn, _hits in sorted(total_rule_hits.items())
                ]
                _plugin_hits: dict[str, int] = {}
                for _t in per_rule:
                    _plugin_hits[_t["plugin"]] = (
                        _plugin_hits.get(_t["plugin"], 0) + _t["entities_matched"]
                    )
                interception_totals = {
                    pid: pdata.get("interceptions", 0)
                    for pid, pdata in (merged_audit.get("plugins") or {}).items()
                }
                _hits_by_rule = {
                    t["rule_id"]: t["entities_matched"] for t in per_rule
                }
                # Every LOADED rule gets a rule_perf entry — rules never
                # evaluated in workers (bidirectional-only or when-gated)
                # have no worker timing but still need plugin attribution
                # for the fitness rollup; without it they collapse into
                # the "(unknown)" plugin row.
                _rule_perf_rows: dict[str, dict[str, Any]] = {}
                for _rn in sorted(set(total_rule_perf) | set(_loaded_rule_defs)):
                    _pr = total_rule_perf.get(_rn) or {}
                    _mc = int(_pr.get("match_calls") or 0)
                    _tns = int(_pr.get("total_ns") or 0)
                    _rule_perf_rows[_rn] = {
                        "plugin": getattr(
                            _loaded_rule_defs.get(_rn), "plugin", ""
                        ) or "",
                        "hits": int(_hits_by_rule.get(_rn, 0)),
                        "match_calls": _mc,
                        "total_ns": _tns,
                        "avg_ns": int(_tns / _mc) if _mc and _tns else 0,
                    }
                rules_payload = {
                    "schema_version": "rule-stats.v1",
                    "rules_fingerprint": self._bsg_rules_fingerprint,
                    "rules_loaded": total_rules_loaded,
                    "rules_loaded_names": sorted(_loaded_rule_defs),
                    "entities_updated": total_entities_tagged,
                    "rule_hits": _hits_by_rule,
                    "plugin_hits": _plugin_hits,
                    "rule_perf": _rule_perf_rows,
                    "interception_totals": interception_totals,
                    "plugin_files": self._bsg_rules_stats.get("plugin_files") or {},
                    "per_rule": per_rule,
                }
            rule_stats["rule_stats_payload"] = rules_payload

            if skip_orphan_pruning:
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
            # the compacted Arrow backend is read-only, so evaluating after
            # this point makes every write-back raise (silently swallowed by
            # per-file isolation — hits counted, stamps lost). Covers
            # synthesized entities (never seen by workers) and stub rules
            # keyed on final resolution state; stub stamps merge into
            # self.stub_entity_meta for the writer finalize channel.
            self.rule_completion_stats = {"evaluated": 0, "hits": {}, "plugins": {}}
            try:
                from batho.modules.graph.rule_completion import (
                    run_rule_completion_pass,
                )

                _rc_rules = self._bsg_rules() or []
                if _rc_rules:
                    self.rule_completion_stats = run_rule_completion_pass(
                        graph,
                        _rc_rules,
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

            self.build_stats = {
                "files_candidates": len(candidates),
                "files_parsed": files_parsed,
                "files_skipped": files_skipped,
                "files_cached": files_cached,
                "errors": errors,
                "entity_count": len(graph.entities),
                "relationship_count": len(graph.relationships),
                "elapsed_seconds": elapsed,
                "workers_used": actual_workers,
                "symbol_resolution_enabled": bool(symbol_resolution_enabled),
                "symbol_index_size": scope_manager.global_symbol_count,
                "import_cycle_count": int(import_cycle_count),
                "inherit_cycle_count": int(inherit_cycle_count),
                "orphan_pruned_count": int(orphan_pruned_count),
                "graph_consistency_issue_count": len(consistency_issues),
                # FIX 8: Use entity_ids_by_type() to avoid full O(E) entity
                # scans. An entity has exactly one type, so the two buckets
                # are disjoint — no double-counting.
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
                "unresolved_resolved_count": int(stub_resolved_count),
                "external_symbol_count": int(external_symbol_count),
                # Phase 5: per-phase timing metrics (milliseconds)
                "project_symbol_ms": round(project_symbol_ms, 1),
                "stub_resolution_ms": round(stub_resolution_ms, 1),
                "lazy_stub_resolution": bool(lazy_stub_resolution),
                "derived_hierarchy_edges": derived_hierarchy_edges,
                "derived_overrides_edges": derived_overrides_edges,
                "derived_rationale_doc_edges": derived_rationale_doc_edges,
                "semantic_tags_added": int(semantic_stats.get("semantic_tags_added", 0)),
                "semantic_edges_added": int(semantic_stats.get("semantic_edges_added", 0)),
                "rules_enabled": bool(rule_stats.get("enabled", False)),
                "rules_loaded": int(rule_stats.get("rules_loaded", 0)),
                "rules_applied": int(rule_stats.get("rules_applied", 0)),
                "entities_rule_tagged": int(rule_stats.get("entities_updated", 0)),
                "rules": rule_stats,
                "security_audit": rule_stats.get("security_audit"),
                "include_gaps": include_gaps_flag,
            }

            self.logger.info(
                "build_graph_complete",
                root=root,
                **self.build_stats,
            )

            if metrics_callback:
                try:
                    metrics_callback("batho.index", self.build_stats)
                except Exception as exc:
                    self.logger.warning("metrics_callback_failed", error=str(exc))

            if verbose:
                self.logger.info(
                    "index_verbose_summary",
                    files_parsed=files_parsed,
                    entity_count=len(graph.entities),
                    files_skipped=files_skipped,
                    files_cached=files_cached,
                )

            # Write snapshots for unindexed files to cache (Bug 1 & Bug 5 Fix)
            if bsg_cache_cfg.get("enabled", True):
                from batho.core.schemas import FileSnapshot
                from batho.utils.hash import compute_bytes_hash
                from batho.utils.file_io import read_file_bytes

                for abs_path_str, rel in self._unindexed_files:
                    try:
                        abs_path = Path(abs_path_str)
                        if abs_path.exists():
                            stat_info = abs_path.stat()
                            size = stat_info.st_size
                            content = read_file_bytes(abs_path_str, max_size_kb=configured_max_file_size_kb, detect_binary=True)
                            if content is not None:
                                content_hash = compute_bytes_hash(content)
                                existing_snap = self._cache.get_file_snapshot(abs_path_str) or self._cache.get_file_snapshot(rel)
                                if existing_snap is None or existing_snap.file_hash != content_hash:
                                    _snap = FileSnapshot.create_opaque(
                                        file_path=abs_path_str,
                                        content=content,
                                        file_size=size,
                                    )
                                    self._cache.set_file_snapshot(_snap)
                    except Exception as e:
                        self.logger.warning("failed_to_write_opaque_snapshot", filepath=abs_path_str, error=str(e))

            # Validate graph consistency before returning
            if consistency_issues:
                self.logger.warning(
                    "initial_graph_consistency_issues",
                    issue_count=len(consistency_issues),
                )
                if broken_relationships and (strict_mode or fail_on_warning):
                    raise RuntimeError(
                        "Initial graph build produced inconsistent relationships"
                    )
                if (import_cycle_count or inherit_cycle_count) and (
                    cycle_fatal or strict_mode or fail_on_warning
                ):
                    raise RuntimeError(
                        "Initial graph build detected cyclic dependencies"
                    )

            self._indexed_files = indexed_files

            self._graph = graph
            return graph

    def index_file(
        self,
        filepath: str,
        extractor: ASTExtractor,
        max_file_size_kb: int | None = None,
        include_gaps: bool = False,
    ) -> tuple[list[Entity], list[Relationship]]:
        """
        Index a single file on-demand (used by the MCP `index_file` tool).

        Always re-parses; updates the cache entry.

        Args:
            filepath: Absolute path to the file.
            extractor: Language-specific ASTExtractor instance.
            max_file_size_kb: Skip if file exceeds this size.
            include_gaps: When True, emit SYNTAX_GLUE entities for full byte coverage.

        Returns:
            (entities, relationships)
        """
        configured_max_file_size_kb = (
            max_file_size_kb
            if max_file_size_kb is not None
            else get_config_cached()["indexer"]["max_file_size_kb"]
        )

        content = read_file_bytes(filepath, max_size_kb=configured_max_file_size_kb, detect_binary=True)
        if content is None:
            return [], []

        try:
            entities, rels = extractor.parse_file(
                filepath, content, include_gaps=include_gaps
            )
        except Exception as exc:
            self.logger.warning("index_file_failed", filepath=filepath, error=str(exc))
            return [], []

        # Apply BSG rules per-file before caching — entities must carry rule
        # metadata when written under a rules-keyed cache variant (matches
        # the parallel worker path semantics in extraction/pipeline.py).
        bsg_rules = self._bsg_rules()
        if bsg_rules:
            try:
                from batho_plugin.rule_engine import (
                    apply_bsg_rules_to_entities,
                )

                from batho_plugin.rule_engine import RuleApplicationError

                entities, _ = apply_bsg_rules_to_entities(
                    entities=entities,
                    relationships=rels,
                    rules=bsg_rules,
                    root_path=(
                        str(self._root)
                        if self._root is not None
                        else str(Path(filepath).parent)
                    ),
                    file_path=filepath,
                    fail_on_rule_error=self._bsg_fail_on_rule_error,
                )
            except RuleApplicationError:
                raise
            except Exception as exc:
                self.logger.warning(
                    "bsg_rules_failed", filepath=filepath, error=str(exc)
                )

        # Cache the extracted entities if cache is enabled
        bsg_cache_cfg = get_config_cached().get("bsg", {}).get("cache", {})
        if bsg_cache_cfg.get("enabled"):
            try:
                stat_info = Path(filepath).stat()
                mtime = stat_info.st_mtime
                size = stat_info.st_size
                content_hash = compute_bytes_hash(content)
                ttl_days = bsg_cache_cfg.get("ttl_days", 30)
                self._cache.set_ast(
                    filepath,
                    content_hash,
                    entities,
                    rels,
                    mtime,
                    size,
                    ttl_days,
                    variant=build_ast_cache_variant(
                        include_gaps=include_gaps,
                        parsing_config=self._effective_parsing_config(),
                        rules_fingerprint=self._bsg_rules_fingerprint,
                        plugin_fingerprint=getattr(
                            self, "_plugin_cache_fingerprint", ""
                        ),
                    ),
                )
            except OSError:
                pass

        return entities, rels

    def reconstruct_file(
        self,
        file_path: str,
        entities: list[Entity] | None = None,
        original_hash: str | None = None,
        original_content: str | None = None,
    ) -> Any:
        """
        Reconstruct a file from its BSG entities.

        If *entities* is None, entities are looked up from the last built
        graph via :meth:`entities_by_file`.

        Args:
            file_path: Path to the file to reconstruct.
            entities: Optional explicit entity list.  If omitted, resolved
                      from the internal graph.
            original_hash: Optional expected SHA256 hash.
            original_content: Optional original content string.

        Returns:
            A ``ReconstructionResult``.

        Raises:
            ReconstructionError: If entities are missing or invalid.
            IntegrityError: If hash verification fails.
        """
        from batho.modules.graph.reconstructor.reconstructor import FileReconstructor

        reconstructor = FileReconstructor()

        # Resolve entities from the in-memory graph if not provided
        if entities is None and hasattr(self, "_graph"):
            entities = list(self._graph.entities_by_file(file_path))

        result = reconstructor.reconstruct_file(
            file_path=file_path,
            entities=entities or [],
            original_hash=original_hash,
            original_content=original_content,
        )
        self._last_reconstruction = result
        return result

    def invalidate(self, filepath: str) -> None:
        """Force re-parse of filepath on the next build_graph call."""
        self._cache.delete_ast_by_path(filepath)

    def stats(self) -> dict[str, int]:
        """Return cache statistics."""
        cache_stats = self._cache.get_stats()
        return {"cached_files": cache_stats["ast_entry_count"]}

    def get_cache_stats(self) -> dict[str, Any]:
        """Get detailed cache statistics for monitoring."""
        return self._cache.get_stats()

    def mark_keep_node(self, node_id: str) -> None:
        """Mark a node to be preserved during orphan pruning."""
        self._keep_nodes.add(node_id)

    def _cycle_key(self, cycle: list[str]) -> tuple[str, ...]:
        if not cycle:
            return ()
        base = cycle[:-1] if len(cycle) > 1 and cycle[0] == cycle[-1] else list(cycle)
        if not base:
            return ()
        rotations = [tuple(base[i:] + base[:i]) for i in range(len(base))]
        return min(rotations)

    def _format_cycle_path(self, graph: "GraphBackend", cycle: list[str]) -> str:
        labels: list[str] = []
        for node_id in cycle:
            entity = graph.get_entity(node_id)
            labels.append(entity.name if entity is not None else node_id)
        return " -> ".join(labels)

    def find_cycles(
        self, graph: "GraphBackend", relationship_type: RelationshipType
    ) -> list[list[str]]:
        adjacency: dict[str, list[str]] = defaultdict(list)
        for rel in graph.relationships:
            if rel.type == relationship_type:
                if rel.source_id == rel.target_id and relationship_type == RelationshipType.IMPORTS:
                    continue  # skip self-loops for imports (recursion, not a cycle)
                adjacency[rel.source_id].append(rel.target_id)

        visited: set[str] = set()
        seen_keys: set[tuple[str, ...]] = set()
        cycles: list[list[str]] = []
        for node in adjacency:
            adjacency[node].sort()

        for start_node in sorted(adjacency):
            if start_node in visited:
                continue

            path_index: dict[str, int] = {}
            path_list: list[str] = []

            # stack holds tuples of (node, neighbor_index)
            stack = [(start_node, 0)]
            visited.add(start_node)
            path_index[start_node] = 0
            path_list.append(start_node)

            while stack:
                node, edge_idx = stack[-1]
                neighbors = adjacency.get(node, [])

                if edge_idx < len(neighbors):
                    neighbor = neighbors[edge_idx]
                    stack[-1] = (node, edge_idx + 1)

                    if neighbor in path_index:
                        # Cycle detected!
                        start_index = path_index[neighbor]
                        cycle = path_list[start_index:] + [neighbor]
                        key = self._cycle_key(cycle)
                        if key and key not in seen_keys:
                            seen_keys.add(key)
                            cycles.append(cycle)
                    elif neighbor not in visited:
                        visited.add(neighbor)
                        path_index[neighbor] = len(path_list)
                        path_list.append(neighbor)
                        stack.append((neighbor, 0))
                else:
                    stack.pop()
                    path_index.pop(node)
                    path_list.pop()

        return cycles

    def _collect_consistency_issues(
        self, graph: "GraphBackend"
    ) -> tuple[list[str], dict[str, int], bool, bool]:
        cfg = get_config_cached()
        graph_cfg = cfg.get("graph", {}) if isinstance(cfg, dict) else {}
        cycle_cfg = graph_cfg.get("cycle_detection", {}) if isinstance(graph_cfg, dict) else {}
        cycle_enabled = bool(cycle_cfg.get("enabled", True))
        cycle_fatal = bool(cycle_cfg.get("fatal", False))

        issues: list[str] = []
        cycle_counts = {"imports": 0, "inherits": 0}

        updater = IncrementalGraphUpdater()
        broken_relationships = not updater.validate_graph_consistency(graph)
        if broken_relationships:
            issues.append("Broken relationships detected in graph")

        if cycle_enabled:
            import_cycles = self.find_cycles(graph, RelationshipType.IMPORTS)
            inherit_cycles = self.find_cycles(graph, RelationshipType.INHERITS)
            cycle_counts["imports"] = len(import_cycles)
            cycle_counts["inherits"] = len(inherit_cycles)

            log_fn = self.logger.error if cycle_fatal else self.logger.warning
            for cycle in import_cycles:
                issues.append(
                    f"Cyclic import detected: {self._format_cycle_path(graph, cycle)}"
                )
                log_fn(
                    "cyclic_import_detected",
                    cycle=self._format_cycle_path(graph, cycle),
                )
            for cycle in inherit_cycles:
                issues.append(
                    f"Cyclic inheritance detected: {self._format_cycle_path(graph, cycle)}"
                )
                log_fn(
                    "cyclic_inheritance_detected",
                    cycle=self._format_cycle_path(graph, cycle),
                )

        return issues, cycle_counts, broken_relationships, cycle_fatal

    def validate_graph_consistency(self, graph: "GraphBackend") -> list[str]:
        """Validate graph consistency and return a list of issues."""
        issues, _, _, _ = self._collect_consistency_issues(graph)
        return issues

    def _is_exported_entity(self, entity: Entity) -> bool:
        meta = dict(entity.metadata or {})
        if meta.get("is_exported"):
            return True
        if meta.get("exported"):
            return True
        return False

    def is_orphan(
        self,
        graph: "GraphBackend",
        node_id: str,
        *,
        keep_exports: bool | None = None,
        keep_entry_points: bool | None = None,
    ) -> bool:
        if node_id in self._keep_nodes:
            return False

        entity = graph.get_entity(node_id)
        if entity is None:
            return False

        cfg = get_config_cached()
        graph_cfg = cfg.get("graph", {}) if isinstance(cfg, dict) else {}
        orphan_cfg = graph_cfg.get("orphan_pruning", {}) if isinstance(graph_cfg, dict) else {}
        keep_entry = (
            keep_entry_points
            if keep_entry_points is not None
            else bool(orphan_cfg.get("keep_entry_points", True))
        )
        keep_exports_flag = (
            keep_exports
            if keep_exports is not None
            else bool(orphan_cfg.get("keep_exports", True))
        )

        if keep_entry and entity.type == EntityType.ENTRY_POINT:
            return False
        if keep_exports_flag and self._is_exported_entity(entity):
            return False

        return not (
            graph.has_incoming_edges(node_id) or graph.has_outgoing_edges(node_id)
        )

    def prune_orphan_nodes(
        self,
        graph: "GraphBackend",
        *,
        keep_exports: bool | None = None,
        keep_entry_points: bool | None = None,
    ) -> int:
        cfg = get_config_cached()
        graph_cfg = cfg.get("graph", {}) if isinstance(cfg, dict) else {}
        orphan_cfg = graph_cfg.get("orphan_pruning", {}) if isinstance(graph_cfg, dict) else {}
        if not bool(orphan_cfg.get("enabled", True)):
            return 0

        keep_entry = (
            keep_entry_points
            if keep_entry_points is not None
            else bool(orphan_cfg.get("keep_entry_points", True))
        )
        keep_exports_flag = (
            keep_exports
            if keep_exports is not None
            else bool(orphan_cfg.get("keep_exports", True))
        )

        # 1. O(E) pass to collect all connected entity IDs
        active_node_ids = set()
        for rel in graph.relationships:
            active_node_ids.add(rel.source_id)
            active_node_ids.add(rel.target_id)

        # 2. O(V) pass to identify orphans using C-optimized set logic
        all_entity_ids = set(graph.entities.keys())
        orphan_ids = all_entity_ids - active_node_ids

        orphans = []
        for node_id in sorted(orphan_ids):
            if node_id in self._keep_nodes:
                continue
            entity = graph.get_entity(node_id)
            if entity is None:
                continue
            if keep_entry and entity.type == EntityType.ENTRY_POINT:
                continue
            # EXTERNAL_SYMBOL entities are reference targets (stdlib/third-party)
            # that may not have incoming edges yet; keep them so dependency
            # resolution benchmarks can find them in the artifact.
            # T13: contextual stubs are EXTERNAL_SYMBOL too — resolved stubs
            # lose their edge (retargeted) and must still be pruned as orphans.
            if entity.type == EntityType.EXTERNAL_SYMBOL and not entity.is_contextual_stub:
                continue
            if keep_exports_flag and self._is_exported_entity(entity):
                continue
            orphans.append(node_id)

        for node_id in orphans:
            # remove_node handles all index cleanup (orphans have no rels by
            # construction, so this is equivalent to the previous inline pops).
            graph.remove_node(node_id)

        if orphans:
            self.logger.info(
                "orphan_nodes_pruned",
                pruned=len(orphans),
            )

        return len(orphans)

    # ------------------------------------------------------------------
    # Internal — cross-file import resolution
    # ------------------------------------------------------------------



    @staticmethod
    def _normalize_ref_token(text: str) -> str:
        normalized = text.strip().strip(",;")
        normalized = re.sub(r"\s+as\s+\w+$", "", normalized).strip()
        if (
            len(normalized) >= 2
            and normalized[0] == normalized[-1]
            and normalized[0] in {'"', "'", "`"}
        ):
            normalized = normalized[1:-1].strip()
        elif normalized.startswith("<") and normalized.endswith(">"):
            normalized = normalized[1:-1].strip()
        return normalized.replace("::", ".").strip()

    @classmethod
    def _lookup_candidates(cls, ref_text: str) -> list[str]:
        base = cls._normalize_ref_token(ref_text)
        if not base:
            return []

        ordered: list[str] = []
        seen: set[str] = set()

        def _add(value: str) -> None:
            token = cls._normalize_ref_token(value)
            if not token or token in seen:
                return
            seen.add(token)
            ordered.append(token)

        _add(base)

        if "/" in base:
            tail = base.rsplit("/", 1)[-1]
            _add(tail)
            if "." in tail:
                _add(tail.rsplit(".", 1)[0])

        if "." in base:
            _add(base.rsplit(".", 1)[-1])

        if ":" in base and not base.startswith(("http://", "https://")):
            _add(base.rsplit(":", 1)[-1])

        return ordered

    @staticmethod
    def _extract_type_references(raw: Any) -> list[str]:
        reserved = {
            "class",
            "extends",
            "implements",
            "interface",
            "public",
            "private",
            "protected",
            "internal",
            "abstract",
            "final",
            "static",
            "trait",
            "struct",
        }

        values: list[str] = []
        if isinstance(raw, list):
            values = [str(item) for item in raw if str(item).strip()]
        elif isinstance(raw, str):
            values = [raw]
        elif raw is not None:
            values = [str(raw)]

        refs: list[str] = []
        seen: set[str] = set()
        for value in values:
            for token in re.findall(r"[A-Za-z_][A-Za-z0-9_\.]*", value):
                lowered = token.lower()
                if lowered in reserved:
                    continue
                if token in seen:
                    continue
                seen.add(token)
                refs.append(token)
        return refs

    def _derive_hierarchy_relations(self, graph: "GraphBackend") -> int:
        """Derive INHERITS/IMPLEMENTS edges from entity metadata."""
        if not graph.entities:
            return 0

        index = self._hierarchy_index(graph)
        evidence = self._hierarchy_evidence(graph)
        class_entities = [
            ent
            for ent in sorted(graph.entities.values(), key=lambda e: e.id)
            if ent.type in self._HIERARCHY_CLASS_TYPES
        ]

        existing = {
            (
                rel.source_id,
                rel.target_id,
                rel.type,
            )
            for rel in graph.relationships
        }

        added = 0
        for entity in class_entities:
            metadata = dict(entity.metadata or {})
            # e5b7c9d1 fix: `bases` refs (C# base_list) mix base classes and
            # interfaces — classify by the resolved target's entity type.
            relation_specs = [
                ("bases", metadata.get("bases")),
                (RelationshipType.INHERITS, metadata.get("extends")),
                (RelationshipType.IMPLEMENTS, metadata.get("implements")),
            ]
            for relation_type, raw_refs in relation_specs:
                for ref in self._extract_type_references(raw_refs):
                    target_id = self._resolve_hierarchy_ref(
                        graph, entity, ref, index, evidence
                    )
                    if not target_id or target_id == entity.id:
                        continue

                    if relation_type == "bases":
                        target_ent = graph.get_entity(target_id)
                        if target_ent is not None and target_ent.type == EntityType.INTERFACE:
                            resolved_type = RelationshipType.IMPLEMENTS
                        else:
                            resolved_type = RelationshipType.INHERITS
                    else:
                        resolved_type = relation_type

                    key = (entity.id, target_id, resolved_type)
                    if key in existing:
                        continue

                    existing.add(key)
                    graph.add_relationship(
                        Relationship(
                            source_id=entity.id,
                            target_id=target_id,
                            type=resolved_type,
                            metadata={"derived": True, "reason": "metadata_hierarchy"},
                        )
                    )
                    added += 1

        return added

    def _doc_text(self, doc: Entity) -> str:
        """Read a DOCUMENT entity's source text from disk (graph entities are
        hollow — raw_content is not materialized at this stage)."""
        path = Path(str(getattr(doc, "file", "") or ""))
        candidates = [path]
        if self._root is not None and not path.is_absolute():
            candidates.append(self._root / path)
        for cand in candidates:
            try:
                if cand.is_file() and cand.stat().st_size <= _DOC_LINK_MAX_BYTES:
                    return cand.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        return ""

    def _derive_rationale_doc_links(self, graph: "GraphBackend") -> int:
        """T5: DOCUMENT → MODULE RATIONALE_FOR edges from path mentions.

        A doc token links to a module only when the token's path segments form
        an exact *unique* suffix of the module's path segments — never a bare
        substring (common segments like `core`/`utils`/`services` must not
        fabricate edges on large repos), and ambiguous suffixes are skipped
        entirely. Cap: 5 edges per document, emitted in deterministic order.

        Build-time-only derivation: this pass sees only the in-build graph.
        On the patch path that graph holds the changed-file batch, so a
        changed doc that mentions an *unchanged* module emits no edge here —
        full `batho build` re-derives over the complete entity set.
        """
        docs = [
            e
            for e in sorted(graph.entities.values(), key=lambda ent: ent.id)
            if e.type == EntityType.DOCUMENT
            and (
                (e.metadata or {}).get("language") == "markdown"
                or str(getattr(e, "file", "")).lower().endswith((".md", ".markdown"))
            )
        ]
        mod_segments: list[tuple[str, list[str]]] = []
        for ent in sorted(graph.entities.values(), key=lambda e: e.id):
            if ent.type == EntityType.MODULE:
                parts = [
                    p
                    for p in str((ent.metadata or {}).get("module_path") or "").split(".")
                    if p
                ]
                if parts:
                    mod_segments.append((ent.id, parts))
        if not docs or not mod_segments:
            return 0

        from batho.modules.extraction.submodules.parser_factory.registry import (
            _EXT_TO_LANG,
        )

        code_exts = {ext.lstrip(".").lower() for ext in _EXT_TO_LANG}
        token_pat = re.compile(r"[A-Za-z0-9_@\-]+(?:[./\\][A-Za-z0-9_@\-]+)+")
        # FIX: suffix-map the module segments once — {suffix tuple -> module
        # ids} (same shape as build_module_suffix_index in package_roots.py).
        # Token matching is then one dict lookup per token instead of an
        # O(modules) scan with a `mparts[-k:]` slice per compare.
        suffix_map: dict[tuple[str, ...], list[str]] = {}
        for mid, mparts in mod_segments:
            for i in range(len(mparts)):
                suffix_map.setdefault(tuple(mparts[i:]), []).append(mid)
        added = 0
        for doc in sorted(docs, key=lambda e: e.id):
            text = self._doc_text(doc)
            if not text:
                continue
            # Per-doc dedupe via the endpoint index — O(degree) instead of an
            # O(R) tuple set materialized over every relationship in the
            # graph just to dedupe ≤5 edges per doc.
            existing = {
                (rel.source_id, rel.target_id, rel.type)
                for rel in graph.get_rels_by_endpoint(doc.id)
            }
            targets: set[str] = set()
            for token in token_pat.findall(text):
                segs = [s for s in re.split(r"[./\\]", token) if s]
                if segs and segs[-1].lower() in code_exts:
                    segs = segs[:-1]
                if len(segs) < 2:
                    continue
                hits = suffix_map.get(tuple(segs), ())
                if len(set(hits)) == 1:
                    targets.add(hits[0])
            for target_id in sorted(targets)[:_DOC_LINK_MAX_TARGETS]:
                key = (doc.id, target_id, RelationshipType.RATIONALE_FOR)
                if key in existing:
                    continue
                existing.add(key)
                graph.add_relationship(
                    Relationship(
                        source_id=doc.id,
                        target_id=target_id,
                        type=RelationshipType.RATIONALE_FOR,
                        metadata={
                            "derived": True,
                            "reason": "doc_module_mention",
                            "edge_class": "annotation",
                            "semantic": True,
                        },
                        confidence=0.75,
                    )
                )
                added += 1
        return added

    def _derive_override_edges(self, graph: "GraphBackend") -> int:
        """Derive OVERRIDES edges from CONTAINS + INHERITS relationships.

        Build-time-only derivation (same scope as _derive_rationale_doc_links):
        on the patch path the graph holds only the changed-file batch, so an
        override whose base/parent lives in an unchanged file emits no edge —
        full `batho build` re-derives over the complete entity set.
        """
        if not graph.entities:
            return 0

        class_methods: dict[str, dict[str, list[str]]] = defaultdict(
            lambda: defaultdict(list)
        )
        parent_map: dict[str, set[str]] = defaultdict(set)
        # FIX 6: accumulate existing, class_methods and parent_map in a single
        # pass over relationships instead of two (one for existing, one for the
        # CONTAINS/INHERITS scan). New OVERRIDES edges are added in a separate
        # subsequent loop so existing is fully populated before deduplication.
        existing: set[tuple[str, str, RelationshipType]] = set()

        for rel in graph.relationships:
            existing.add((rel.source_id, rel.target_id, rel.type))
            if rel.type == RelationshipType.CONTAINS:
                parent = graph.get_entity(rel.source_id)
                child = graph.get_entity(rel.target_id)
                if parent is None or child is None:
                    continue
                if parent.type != EntityType.CLASS or child.type != EntityType.METHOD:
                    continue
                class_methods[parent.id][child.name].append(child.id)
            elif rel.type == RelationshipType.INHERITS:
                source = graph.get_entity(rel.source_id)
                target = graph.get_entity(rel.target_id)
                if source is None or target is None:
                    continue
                if source.type != EntityType.CLASS or target.type != EntityType.CLASS:
                    continue
                parent_map[source.id].add(target.id)

        added = 0
        for class_id in sorted(class_methods):
            methods_by_name = class_methods[class_id]
            if not methods_by_name:
                continue

            stack = sorted(parent_map.get(class_id, set()))
            visited: set[str] = set()
            ancestors: list[str] = []
            while stack:
                ancestor_id = stack.pop()
                if ancestor_id in visited:
                    continue
                visited.add(ancestor_id)
                ancestors.append(ancestor_id)
                stack.extend(sorted(parent_map.get(ancestor_id, set())))

            for ancestor_id in sorted(ancestors):
                ancestor_methods = class_methods.get(ancestor_id, {})
                if not ancestor_methods:
                    continue

                for method_name in sorted(methods_by_name):
                    child_method_ids = methods_by_name[method_name]
                    parent_method_ids = ancestor_methods.get(method_name, [])
                    if not parent_method_ids:
                        continue

                    for child_method_id in sorted(child_method_ids):
                        for parent_method_id in sorted(parent_method_ids):
                            if child_method_id == parent_method_id:
                                continue
                            key = (
                                child_method_id,
                                parent_method_id,
                                RelationshipType.OVERRIDES,
                            )
                            if key in existing:
                                continue

                            existing.add(key)
                            graph.add_relationship(
                                Relationship(
                                    source_id=child_method_id,
                                    target_id=parent_method_id,
                                    type=RelationshipType.OVERRIDES,
                                    metadata={
                                        "derived": True,
                                        "reason": "method_name_and_inheritance",
                                    },
                                )
                            )
                            added += 1

        return added

    def _merge_security_audits(self, audit1: dict, audit2: dict) -> dict:
        merged = {
            "schema_version": "interception-stats.v1",
            "plugins": {},
        }
        for audit in (audit1, audit2):
            if not audit:
                continue
            for plugin_id, data in audit.get("plugins", {}).items():
                if plugin_id in merged["plugins"]:
                    merged["plugins"][plugin_id]["interceptions"] += data.get("interceptions", 0)
                else:
                    merged["plugins"][plugin_id] = {
                        "plugin_id": plugin_id,
                        "name": data.get("name", ""),
                        "interceptions": data.get("interceptions", 0),
                    }
        return merged
