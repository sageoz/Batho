"""Arrow-backed columnar graph storage (``ArrowGraph``).

A drop-in alternative to :class:`InMemoryGraph` that bounds peak RSS during
full builds by streaming extracted rows to Arrow IPC files and, after
post-processing, compacting them into memory-mapped IPC files with CSR/CSC
adjacency indexes.

Lifecycle (three phases):

1. **Stream (extraction/materialization).** ``add_entity`` / ``add_relationship``
   (and batch variants) append row dicts to small in-memory buffers that flush
   to ``entities.stream.arrow`` / ``rels.stream.arrow`` once row- or
   byte-thresholds are crossed. Only entity/relationship *id sets* are kept
   resident for dedup and ``__contains__``. The graph is write-only in this
   phase.
2. **Objects (post-processing).** ``_load_stream_to_dicts()`` decodes the
   streams once (last-wins dedup on entity id, mirroring ``InMemoryGraph``
   overwrite semantics) into resident ``Entity``/``Relationship`` objects plus
   secondary indexes. All read and mutation methods operate on these objects.
   Any read/mutation called before an explicit load triggers it implicitly.
3. **Compact (consumption).** ``compact()`` writes unified IPC files
   (uncompressed, so they can be memory-mapped), opens them via
   :func:`pyarrow.memory_map`, builds CSR/CSC adjacency + secondary row
   indexes, and frees the Phase-2 dicts. The graph is read-only afterwards;
   mutations raise ``RuntimeError``.

``close()`` releases the mmap handles and releases the owned staging
directory (removing only known artifacts in a pre-existing directory).
Schemas/row conversion live in ``arrow_schema.py``, staging ownership in
``arrow_staging.py``, views in ``arrow_views.py``, compaction in
``arrow_compact.py``, and reads/queries in ``arrow_query.py``; the public
module surface is re-exported here for compatibility.
"""

from __future__ import annotations

import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Iterator

import numpy as np
import pyarrow as pa

from batho.core.schemas import (
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
)
from batho.utils.logging import get_logger

from batho.modules.graph.builder.arrow_compact import ArrowCompactMixin
from batho.modules.graph.builder.arrow_query import ArrowQueryMixin
from batho.modules.graph.builder.arrow_schema import (
    ENTITY_ARROW_SCHEMA,
    REL_ARROW_SCHEMA,
    _ENTITY_CORE,
    _ENTITY_EXTRAS_EXCLUDE,
    _REL_CORE,
    _REL_EXTRAS_EXCLUDE,
    _entity_affects_structure,
    _entity_arrays,
    _entity_batch,
    _estimate_row_bytes,
    _rel_arrays,
    _rel_batch,
    entity_to_row,
    rel_to_row,
    row_to_entity,
    row_to_rel,
)
from batho.modules.graph.builder.arrow_staging import (
    _ACTIVE_STAGING_OWNERS,
    _STAGING_FILENAMES,
    _STAGING_OWNER_FILENAME,
    _STAGING_OWNERS_LOCK,
    StagingDirInUseError,
    _claim_staging_dir,
    _pid_is_alive,
    _read_owner_marker,
    _release_staging_dir,
    _unlink_staging_artifacts,
)
from batho.modules.graph.builder.arrow_views import ArrowEntityView, ArrowRelView

LOGGER = get_logger(__name__, component="arrow_graph")


# ---------------------------------------------------------------------------
# ArrowGraph
# ---------------------------------------------------------------------------


class ArrowGraph(ArrowCompactMixin, ArrowQueryMixin):
    """Columnar, memory-mapped graph backend — drop-in for ``InMemoryGraph``.

    See module docstring for the three-phase lifecycle. Not thread-safe;
    ``build_graph`` post-processing runs on the main thread.
    """

    def __init__(
        self,
        staging_dir: str | Path,
        flush_rows: int = 5000,
        flush_bytes_mb: float = 1.0,
        recompact_delta_ratio: float = 0.10,
    ) -> None:
        self._staging_dir = Path(staging_dir).resolve()
        # Whether the staging dir already existed (controls safe cleanup in
        # close(): pre-existing dirs only have known artifacts removed).
        self._staging_preexisted = self._staging_dir.exists()
        resolved_flush_rows = max(1, int(flush_rows))
        resolved_flush_bytes = max(1, int(flush_bytes_mb * 1024 * 1024))
        resolved_delta_ratio = float(recompact_delta_ratio)
        self._owner_token = uuid.uuid4().hex
        self._owns_staging = False
        _claim_staging_dir(self._staging_dir, self._owner_token)
        self._owns_staging = True
        self._flush_rows = resolved_flush_rows
        self._flush_bytes = resolved_flush_bytes
        # Reserved for future delta-overlay re-compaction; stored but unused.
        self._recompact_delta_ratio = resolved_delta_ratio

        # Phase 1: stream buffers + id sets (only persistent resident state)
        self._entity_buffer: list[dict[str, Any]] = []
        self._rel_buffer: list[dict[str, Any]] = []
        self._entity_buffer_bytes = 0
        self._rel_buffer_bytes = 0

        self._rel_ids: set[str] = set()
        self._entity_stream: Any = None  # pa.ipc stream writer
        self._rel_stream: Any = None
        self._entity_stream_path = self._staging_dir / "entities.stream.arrow"
        self._rel_stream_path = self._staging_dir / "rels.stream.arrow"

        # Phase 3 column caches (populated at compact) + entity read cache
        self._entity_columns: dict[str, Any] = {}
        self._rel_columns: dict[str, Any] = {}
        self._entity_cache: OrderedDict[str, Entity] = OrderedDict()

        # Phase 2: object maps + secondary indexes (authoritative once loaded)
        self._phase2_loaded = False
        self._entity_dicts: dict[str, Entity] = {}
        self._rel_dicts: list[Relationship] = []
        self._by_file: dict[str, set[str]] = {}
        self._by_type: dict[EntityType, set[str]] = {}
        self._rels_by_endpoint: dict[str, list[int]] = {}
        self._rel_id_to_idx: dict[str, int] = {}
        # Monotonic revision counters for derived-index caches. Pure external
        # annotations do not advance the entity version (see helper above).
        self._entity_structure_version = 0
        self._relationship_version = 0

        # Phase 3: compacted mmap state
        self._compacted = False
        self._entity_mmap: Any = None
        self._rel_mmap: Any = None
        self._entity_table: pa.Table | None = None
        self._rel_table: pa.Table | None = None
        self._entity_row_map: dict[str, int] = {}
        self._row_entity_ids: list[str] = []
        self._csr_offsets: np.ndarray | None = None
        self._csr_indices: np.ndarray | None = None
        self._csc_offsets: np.ndarray | None = None
        self._csc_indices: np.ndarray | None = None
        # Endpoint id (not an entity row) -> rel rows, for rels whose endpoint
        # is not an entity in the graph (external: refs, legacy file paths).
        self._external_out: dict[str, list[int]] = {}
        self._external_in: dict[str, list[int]] = {}
        self._by_file_rows: dict[str, list[int]] = {}
        self._by_type_rows: dict[str, list[int]] = {}
        self._rel_count_compacted = 0

        self._closed = False
        self._entity_view = ArrowEntityView(self)
        self._rel_view = ArrowRelView(self)

    def add_entity(self, entity: Entity) -> None:
        if self._compacted:
            raise RuntimeError(
                "ArrowGraph is compacted (read-only); additions are only "
                "allowed before compact()"
            )

        if self._phase2_active:
            self._put_entity(entity.id, entity)
            return
        if _entity_affects_structure(entity):
            self._entity_structure_version += 1
        self._entity_buffer.append(entity_to_row(entity))
        self._entity_buffer_bytes += _estimate_row_bytes(self._entity_buffer[-1])
        if (
            len(self._entity_buffer) >= self._flush_rows
            or self._entity_buffer_bytes >= self._flush_bytes
        ):
            self._flush_entity_buffer()

    def add_entities_batch(self, entities: list[Entity]) -> None:
        for entity in entities:
            self.add_entity(entity)

    def add_relationship(self, relationship: Relationship) -> None:
        if self._compacted:
            raise RuntimeError(
                "ArrowGraph is compacted (read-only); additions are only "
                "allowed before compact()"
            )
        if relationship.id in self._rel_ids:
            return
        self._rel_ids.add(relationship.id)
        self._relationship_version += 1
        if self._phase2_active:
            self._rel_dicts.append(relationship)
            idx = len(self._rel_dicts) - 1
            self._rels_by_endpoint.setdefault(relationship.source_id, []).append(idx)
            self._rels_by_endpoint.setdefault(relationship.target_id, []).append(idx)
            self._rel_id_to_idx[relationship.id] = idx
            return
        self._rel_buffer.append(rel_to_row(relationship))
        self._rel_buffer_bytes += _estimate_row_bytes(self._rel_buffer[-1])
        if (
            len(self._rel_buffer) >= self._flush_rows
            or self._rel_buffer_bytes >= self._flush_bytes
        ):
            self._flush_rel_buffer()

    def add_relationships_batch(self, relationships: list[Relationship]) -> None:
        for relationship in relationships:
            self.add_relationship(relationship)

    def _flush_entity_buffer(self) -> None:
        if not self._entity_buffer:
            return
        if self._entity_stream is None:
            self._entity_stream = pa.ipc.new_stream(
                str(self._entity_stream_path), ENTITY_ARROW_SCHEMA
            )
        self._entity_stream.write_batch(_entity_batch(self._entity_buffer))
        self._entity_buffer = []
        self._entity_buffer_bytes = 0

    def _flush_rel_buffer(self) -> None:
        if not self._rel_buffer:
            return
        if self._rel_stream is None:
            self._rel_stream = pa.ipc.new_stream(
                str(self._rel_stream_path), REL_ARROW_SCHEMA
            )
        self._rel_stream.write_batch(_rel_batch(self._rel_buffer))
        self._rel_buffer = []
        self._rel_buffer_bytes = 0

    def _close_streams(self) -> None:
        if self._entity_stream is not None:
            self._entity_stream.close()
            self._entity_stream = None
        if self._rel_stream is not None:
            self._rel_stream.close()
            self._rel_stream = None

    @property
    def _phase2_active(self) -> bool:
        return self._phase2_loaded and not self._compacted

    def _load_stream_to_dicts(self) -> None:
        """Read the IPC streams back into Phase-2 dicts (idempotent).

        Flushes pending buffers first, then loads entities last-wins (mirroring
        ``InMemoryGraph`` overwrite semantics) and relationships in stream
        order, builds secondary indexes, and deletes the stream files.
        """
        if self._phase2_loaded or self._compacted:
            return
        self._flush_entity_buffer()
        self._flush_rel_buffer()
        self._close_streams()

        entity_objs: dict[str, Entity] = {}
        if self._entity_stream_path.exists():
            with pa.ipc.open_stream(str(self._entity_stream_path)) as reader:
                for batch in reader:
                    for row in batch.to_pylist():
                        entity = row_to_entity(row)
                        entity_objs[row["entity_id"]] = entity  # last-wins

        rel_objs: list[Relationship] = []
        if self._rel_stream_path.exists():
            with pa.ipc.open_stream(str(self._rel_stream_path)) as reader:
                for batch in reader:
                    for row in batch.to_pylist():
                        rel_objs.append(row_to_rel(row))

        self._entity_dicts = entity_objs
        self._rel_dicts = rel_objs
        self._by_file = {}
        self._by_type = {}
        for eid, entity in entity_objs.items():
            self._by_file.setdefault(entity.file, set()).add(eid)
            self._by_type.setdefault(entity.type, set()).add(eid)
        self._rebuild_rel_indexes()
        self._phase2_loaded = True

        for path in (self._entity_stream_path, self._rel_stream_path):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                LOGGER.debug(
                    "arrow_stream_cleanup_failed",
                    path=str(path),
                    error=str(exc),
                )

    def _ensure_phase2(self) -> None:
        if not self._phase2_loaded and not self._compacted:
            self._load_stream_to_dicts()

    def _rebuild_rel_indexes(self) -> None:
        by_endpoint: dict[str, list[int]] = {}
        id_to_idx: dict[str, int] = {}
        for idx, rel in enumerate(self._rel_dicts):
            by_endpoint.setdefault(rel.source_id, []).append(idx)
            by_endpoint.setdefault(rel.target_id, []).append(idx)
            id_to_idx[rel.id] = idx
        self._rels_by_endpoint = by_endpoint
        self._rel_id_to_idx = id_to_idx

    def _require_mutable(self) -> None:
        if self._compacted:
            raise RuntimeError(
                "ArrowGraph is compacted (read-only); mutations are only "
                "allowed before compact()"
            )
        self._ensure_phase2()

    def _put_entity(self, entity_id: str, entity: Entity) -> None:
        old = self._entity_dicts.get(entity_id)
        if old is not None:
            if old.file != entity.file:
                self._by_file.get(old.file, set()).discard(entity_id)
            if old.type != entity.type:
                self._by_type.get(old.type, set()).discard(entity_id)
        self._entity_dicts[entity_id] = entity
        self._by_file.setdefault(entity.file, set()).add(entity_id)
        self._by_type.setdefault(entity.type, set()).add(entity_id)
        if (old is not None and _entity_affects_structure(old)) or _entity_affects_structure(entity):
            self._entity_structure_version += 1

    def update_entity(self, entity_id: str, entity: Entity) -> None:
        """Insert or replace an entity, maintaining secondary indexes."""
        self._require_mutable()
        self._put_entity(entity_id, entity)

    def update_relationships(self, relationships: list[Relationship]) -> None:
        """Replace the full relationship list and rebuild endpoint indexes."""
        self._require_mutable()
        self._rel_dicts = list(relationships)
        self._rel_ids = {rel.id for rel in relationships}
        self._relationship_version += 1
        self._rebuild_rel_indexes()

    def update_relationship(self, relationship: Relationship) -> None:
        """Replace a single relationship (matched by id)."""
        self._require_mutable()
        idx = self._rel_id_to_idx.get(relationship.id)
        if idx is None:
            self.add_relationship(relationship)
            return
        old = self._rel_dicts[idx]
        self._rel_dicts[idx] = relationship
        self._relationship_version += 1
        for endpoint in (old.source_id, old.target_id):
            lst = self._rels_by_endpoint.get(endpoint)
            if lst and idx in lst:
                lst.remove(idx)
        self._rels_by_endpoint.setdefault(relationship.source_id, []).append(idx)
        self._rels_by_endpoint.setdefault(relationship.target_id, []).append(idx)

    def _detach_relationship_rows(self, rel_idxs: set[int]) -> None:
        """Remove relationship rows by index and rebuild endpoint indexes."""
        if not rel_idxs:
            return
        for idx in rel_idxs:
            self._rel_ids.discard(self._rel_dicts[idx].id)
        self._rel_dicts = [
            rel for i, rel in enumerate(self._rel_dicts) if i not in rel_idxs
        ]
        self._relationship_version += 1
        self._rebuild_rel_indexes()

    def remove_node(self, entity_id: str) -> bool:
        """Remove an entity and detach its relationships (mirrors InMemoryGraph)."""
        self._require_mutable()
        entity = self._entity_dicts.pop(entity_id, None)
        if entity is None:
            return False
        if _entity_affects_structure(entity):
            self._entity_structure_version += 1

        file_set = self._by_file.get(entity.file)
        if file_set is not None:
            file_set.discard(entity_id)
        type_set = self._by_type.get(entity.type)
        if type_set is not None:
            type_set.discard(entity_id)

        rel_idxs = self._rels_by_endpoint.pop(entity_id, [])
        self._detach_relationship_rows(set(rel_idxs))
        return True

    def evict_file_graph(self, file_path: str) -> None:
        """Remove all entities (and attached relationships) for a file."""
        self._require_mutable()
        entity_ids = list(self._by_file.get(file_path, ()))
        if not entity_ids:
            return

        rel_idxs: set[int] = set()
        for eid in entity_ids:
            entity = self._entity_dicts.pop(eid, None)
            if entity is not None:
                if _entity_affects_structure(entity):
                    self._entity_structure_version += 1
                type_set = self._by_type.get(entity.type)
                if type_set is not None:
                    type_set.discard(eid)

            rel_idxs.update(self._rels_by_endpoint.pop(eid, ()))
        self._by_file.pop(file_path, None)
        self._detach_relationship_rows(rel_idxs)

    def enrich_from_storage_view(self, storage_view_data: dict[str, Any]) -> None:
        """Enrich entities from a storage-view payload (protocol parity).

        Applies the same field whitelist as InMemoryGraph (raw_content /
        raw_bytes, with hex decode for raw_bytes). Raw fields are not
        representable in the Arrow schema and are dropped at compact time
        (the graph never carries raw content).
        """
        if not storage_view_data:
            return
        self._require_mutable()
        for file_entry in storage_view_data.get("files", []):
            for entity_data in file_entry.get("entities", []):
                entity_id = entity_data.get("id")
                if entity_id and entity_id in self._entity_dicts:
                    entity = self._entity_dicts[entity_id]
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
                        self._put_entity(
                            entity_id, entity.model_copy(update=updates)
                        )

    def close(self) -> None:
        """Release mmap handles and remove the staging directory (idempotent)."""
        if self._closed:
            return
        self._closed = True
        self._close_streams()
        self._entity_table = None
        self._rel_table = None
        for mmap_file in (self._entity_mmap, self._rel_mmap):
            if mmap_file is not None:
                try:
                    mmap_file.close()
                except Exception as exc:
                    LOGGER.debug(
                        "arrow_graph_mmap_close_failed", error=str(exc)
                    )
        self._entity_mmap = None
        self._rel_mmap = None
        self._entity_columns = {}
        self._rel_columns = {}
        self._entity_cache = OrderedDict()
        if self._owns_staging:
            _release_staging_dir(
                self._staging_dir, self._owner_token, self._staging_preexisted
            )
            self._owns_staging = False

    def __len__(self) -> int:
        self._ensure_phase2()
        if self._compacted:
            return len(self._row_entity_ids)
        return len(self._entity_dicts)

    def __contains__(self, entity_id: str) -> bool:
        self._ensure_phase2()
        if self._compacted:
            return entity_id in self._entity_row_map
        return entity_id in self._entity_dicts

    def __repr__(self) -> str:
        return (
            f"ArrowGraph(backend='arrow', entities={len(self)}, "
            f"relationships={self._rel_count()}, compacted={self._compacted})"
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any], staging_dir: str | Path) -> "ArrowGraph":
        """Rebuild an ArrowGraph from a ``to_dict`` payload.

        Signature deviation from ``InMemoryGraph.from_dict``: requires a
        ``staging_dir`` for the Arrow staging area.
        """
        graph = cls(staging_dir=staging_dir)
        for e_data in data.get("entities_by_id", {}).values():
            graph.add_entity(Entity.from_dict(e_data))
        for r_data in data.get("relationships", []):
            graph.add_relationship(Relationship.from_dict(r_data))
        return graph
