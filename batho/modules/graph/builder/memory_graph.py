"""batho/modules/graph/builder/memory_graph.py — in-memory graph backend.

Stores entities and relationships with O(k) secondary indexes
(``_by_file``, ``_by_type``, ``_rels_by_endpoint``) and lazily built
adjacency lists. Every structural mutation advances a monotonic revision
counter (``entity_structure_version`` / ``relationship_version``) so
derived caches can invalidate on graph changes instead of object identity.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

if TYPE_CHECKING:
    from batho.core.schemas import FileSnapshot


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
        # such as IncrementalGraphUpdater.remove_entities_for_file /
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
        if (
            old is not None and _entity_affects_structure(old)
        ) or _entity_affects_structure(entity):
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
            endpoint for rel in all_rels for endpoint in (rel.source_id, rel.target_id)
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
                self._adj_out.setdefault(relationship.source_id, []).append(
                    relationship.target_id
                )
            if self._adj_in is not None:
                self._adj_in.setdefault(relationship.target_id, []).append(
                    relationship.source_id
                )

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
                    self._adj_out.setdefault(relationship.source_id, []).append(
                        relationship.target_id
                    )
                if self._adj_in is not None:
                    self._adj_in.setdefault(relationship.target_id, []).append(
                        relationship.source_id
                    )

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
                (
                    i
                    for i, r in enumerate(self.relationships)
                    if r.id == relationship.id
                ),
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
                    self._adj_out.setdefault(relationship.source_id, []).append(
                        relationship.target_id
                    )
                if self._adj_in is not None:
                    self._adj_in.setdefault(relationship.target_id, []).append(
                        relationship.source_id
                    )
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
            relationship_types[rel.type.value] = (
                relationship_types.get(rel.type.value, 0) + 1
            )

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
                            self.entities[entity_id] = entity.model_copy(update=updates)

    def __len__(self) -> int:
        return len(self.entities)

    def __contains__(self, entity_id: str) -> bool:
        return entity_id in self.entities

    def __repr__(self) -> str:
        return f"InMemoryGraph(entities={len(self.entities)}, relationships={len(self.relationships)})"
