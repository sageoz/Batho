"""batho/modules/graph/builder/arrow_query.py — ArrowGraph read and query surface.

Traversal, secondary-index lookups, statistics, and dict serialization.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType
from batho.modules.graph.builder.arrow_views import ArrowEntityView, ArrowRelView

if TYPE_CHECKING:
    from batho.modules.graph.builder.arrow_graph import ArrowGraph


class ArrowQueryMixin:
    """Graph read API shared by both Phase-2 and compacted states."""

    @property
    def entities(self) -> ArrowEntityView:
        return self._entity_view

    @property
    def relationships(self) -> ArrowRelView:
        return self._rel_view

    @property
    def entity_structure_version(self) -> int:
        return self._entity_structure_version

    @property
    def relationship_version(self) -> int:
        return self._relationship_version

    def neighbors(self, entity_id: str, direction: str = "out") -> list[str]:
        self._ensure_phase2()
        if not self._compacted:
            indices = self._rels_by_endpoint.get(entity_id, [])
            out: list[str] = []
            in_: list[str] = []
            for idx in dict.fromkeys(indices):
                rel = self._rel_dicts[idx]
                if rel.source_id == entity_id:
                    out.append(rel.target_id)
                if rel.target_id == entity_id:
                    in_.append(rel.source_id)
        else:
            entity_row = self._entity_row_map.get(entity_id)
            out_rows: list[int] = []
            in_rows: list[int] = []
            if entity_row is not None:
                assert self._csr_offsets is not None and self._csr_indices is not None
                assert self._csc_offsets is not None and self._csc_indices is not None
                out_rows = self._csr_slice(
                    self._csr_offsets, self._csr_indices, entity_row
                )
                in_rows = self._csr_slice(
                    self._csc_offsets, self._csc_indices, entity_row
                )
            out_rows.extend(self._external_out.get(entity_id, []))
            in_rows.extend(self._external_in.get(entity_id, []))
            assert self._rel_table is not None
            target_col = self._rel_table.column("target_id")
            source_col = self._rel_table.column("source_id")
            out = (
                target_col.take(pa.array(out_rows, pa.int64())).to_pylist()
                if out_rows
                else []
            )
            in_ = (
                source_col.take(pa.array(in_rows, pa.int64())).to_pylist()
                if in_rows
                else []
            )
        if direction == "out":
            return out
        if direction == "in":
            return in_
        return list(dict.fromkeys(out + in_))

    def has_incoming_edges(self, entity_id: str) -> bool:
        return bool(self.neighbors(entity_id, "in"))

    def has_outgoing_edges(self, entity_id: str) -> bool:
        return bool(self.neighbors(entity_id, "out"))

    def entities_by_file(self, file_path: str) -> list[Entity]:
        self._ensure_phase2()
        if self._compacted:
            return [
                self._entity_at(row) for row in self._by_file_rows.get(file_path, [])
            ]
        return [
            self._entity_dicts[eid]
            for eid in self._by_file.get(file_path, ())
            if eid in self._entity_dicts
        ]

    def entities_by_type(self, entity_type: EntityType) -> list[Entity]:
        self._ensure_phase2()
        if self._compacted:
            return [
                self._entity_at(row)
                for row in self._by_type_rows.get(entity_type.name, [])
            ]
        return [
            self._entity_dicts[eid]
            for eid in self._by_type.get(entity_type, ())
            if eid in self._entity_dicts
        ]

    def get_rels_by_endpoint(self, entity_id: str) -> list[Relationship]:
        """Return all relationships where ``entity_id`` is source or target."""
        self._ensure_phase2()
        if not self._compacted:
            return [
                self._rel_dicts[idx]
                for idx in self._rels_by_endpoint.get(entity_id, [])
            ]
        entity_row = self._entity_row_map.get(entity_id)
        rows: list[int] = []
        if entity_row is not None:
            assert self._csr_offsets is not None and self._csr_indices is not None
            assert self._csc_offsets is not None and self._csc_indices is not None
            rows.extend(
                self._csr_slice(self._csr_offsets, self._csr_indices, entity_row)
            )
            rows.extend(
                self._csr_slice(self._csc_offsets, self._csc_indices, entity_row)
            )
        rows.extend(self._external_out.get(entity_id, []))
        rows.extend(self._external_in.get(entity_id, []))
        # No dedup: CSR and CSC slices only intersect on self-loops, which
        # InMemoryGraph's endpoint index also returns twice (source+target).
        return [self._rel_at(row) for row in rows]

    def degree_by_endpoint(self, entity_id: str) -> int:
        """Count relationships touching ``entity_id`` without reconstructing them.

        Post-compact this reads CSR/CSC offset deltas directly (O(1)); the
        result matches ``len(get_rels_by_endpoint(entity_id))`` including
        double-counted self-loops.
        """
        self._ensure_phase2()
        if not self._compacted:
            return len(self._rels_by_endpoint.get(entity_id, ()))
        total = len(self._external_out.get(entity_id, ())) + len(
            self._external_in.get(entity_id, ())
        )
        entity_row = self._entity_row_map.get(entity_id)
        if entity_row is None:
            return total
        assert self._csr_offsets is not None and self._csc_offsets is not None
        return (
            int(self._csr_offsets[entity_row + 1] - self._csr_offsets[entity_row])
            + int(self._csc_offsets[entity_row + 1] - self._csc_offsets[entity_row])
            + total
        )

    def entity_ids_by_type(self, entity_type: EntityType) -> list[str]:
        """Return entity ids of a type without reconstructing entities."""
        self._ensure_phase2()
        if self._compacted:
            rows = self._by_type_rows.get(entity_type.name, [])
            return [self._row_entity_ids[i] for i in rows]
        return [
            eid
            for eid in self._by_type.get(entity_type, ())
            if eid in self._entity_dicts
        ]

    def get_all_nodes(self) -> list[str]:
        self._ensure_phase2()
        if self._compacted:
            return list(self._row_entity_ids)
        return list(self._entity_dicts.keys())

    def root_entities(self) -> list[Entity]:
        self._ensure_phase2()
        if self._compacted:
            assert self._entity_table is not None
            parent_col = self._entity_table.column("parent_id")
            null_mask = pc.is_null(parent_col).to_numpy()
            root_rows = np.flatnonzero(null_mask)
            return [self._entity_at(int(row)) for row in root_rows]
        return [
            entity for entity in self._entity_dicts.values() if entity.parent_id is None
        ]

    def stats(self) -> dict[str, Any]:
        """Get statistics about the graph (same keys as InMemoryGraph)."""
        self._ensure_phase2()
        if self._compacted:
            assert self._entity_table is not None and self._rel_table is not None
            entity_type_counts = pc.value_counts(
                self._entity_table.column("entity_type")
            ).to_pylist()
            entity_types = {
                EntityType[entry["values"]].value: entry["counts"]
                for entry in entity_type_counts
            }
            rel_type_counts = pc.value_counts(
                self._rel_table.column("rel_type")
            ).to_pylist()
            relationship_types = {
                RelationshipType[entry["values"]].value: entry["counts"]
                for entry in rel_type_counts
            }
            return {
                "entity_count": len(self._row_entity_ids),
                "relationship_count": self._rel_count_compacted,
                "file_count": len(self._by_file_rows),
                "entity_types": entity_types,
                "total_entities": len(self._row_entity_ids),
                "total_relationships": self._rel_count_compacted,
                "relationship_types": relationship_types,
                "files_indexed": len(self._by_file_rows),
                "indexes_valid": True,
            }
        entity_types: dict[int, int] = {}
        for etype, ids in self._by_type.items():
            count = sum(1 for eid in ids if eid in self._entity_dicts)
            if count:
                entity_types[etype.value] = count
        relationship_types: dict[int, int] = {}
        for rel in self._rel_dicts:
            key = rel.type.value
            relationship_types[key] = relationship_types.get(key, 0) + 1
        return {
            "entity_count": len(self._entity_dicts),
            "relationship_count": len(self._rel_dicts),
            "file_count": len(self._by_file),
            "entity_types": entity_types,
            "total_entities": len(self._entity_dicts),
            "total_relationships": len(self._rel_dicts),
            "relationship_types": relationship_types,
            "files_indexed": len(self._by_file),
            "indexes_valid": self._phase2_loaded,
        }

    def to_dict(self, *, view: str = "storage") -> dict[str, Any]:
        entities_by_id: dict[str, Any] = {}
        entities_list: list[Any] = []
        for eid, entity in self.entities.items():
            payload = entity.to_dict(view=view)
            entities_by_id[eid] = payload
            entities_list.append(payload)
        return {
            "entities": entities_list,
            "entities_by_id": entities_by_id,
            "relationships": [rel.to_dict() for rel in self.relationships],
        }
