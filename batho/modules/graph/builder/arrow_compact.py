"""batho/modules/graph/builder/arrow_compact.py — ArrowGraph compaction and row decode.

Phase-3 compaction: writes mmap-able IPC tables, builds CSR/CSC adjacency
and secondary row indexes, frees Phase-2 dicts, and decodes rows on read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Iterator

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from batho.core.schemas import Entity, Relationship
from batho.modules.graph.builder.arrow_schema import (
    ENTITY_ARROW_SCHEMA,
    REL_ARROW_SCHEMA,
    _entity_arrays,
    _rel_arrays,
    entity_to_row,
    rel_to_row,
    row_to_entity,
    row_to_rel,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="arrow_compact")


class ArrowCompactMixin:
    """Compaction, row reconstruction, and iterator helpers."""

    def compact(self) -> None:
        """Compact Phase-2 dicts into memory-mapped IPC files (idempotent).

        Writes unified Arrow IPC files (uncompressed — required for mmap),
        opens them via :func:`pyarrow.memory_map`, builds CSR/CSC adjacency
        indexes plus secondary row indexes, and frees Phase-2 state.
        """
        if self._compacted or self._closed:
            return
        self._ensure_phase2()

        entity_rows = [entity_to_row(ent) for ent in self._entity_dicts.values()]
        entity_table = pa.Table.from_arrays(
            _entity_arrays(entity_rows), schema=ENTITY_ARROW_SCHEMA
        )
        rel_table = pa.Table.from_arrays(
            _rel_arrays([rel_to_row(rel) for rel in self._rel_dicts]),
            schema=REL_ARROW_SCHEMA,
        )

        entity_path = self._staging_dir / "entities.arrow"
        rel_path = self._staging_dir / "rels.arrow"
        options = pa.ipc.IpcWriteOptions(compression=None)  # required for mmap
        with pa.ipc.new_file(
            str(entity_path), ENTITY_ARROW_SCHEMA, options=options
        ) as writer:
            writer.write_table(entity_table)
        with pa.ipc.new_file(
            str(rel_path), REL_ARROW_SCHEMA, options=options
        ) as writer:
            writer.write_table(rel_table)

        self._entity_mmap = pa.memory_map(str(entity_path), "r")
        self._rel_mmap = pa.memory_map(str(rel_path), "r")
        self._entity_table = (
            pa.ipc.open_file(self._entity_mmap).read_all().combine_chunks()
        )
        self._rel_table = pa.ipc.open_file(self._rel_mmap).read_all().combine_chunks()

        # Preserve Phase-2 dict keys as entity identity (InMemoryGraph parity):
        # post-processing may evolve entities so their content-computed id
        # changes (e.g. semantic rules retag type/name), while relationships
        # extracted earlier still reference the original id. The dict key is
        # the stable identity; row order matches entity_rows above.
        self._row_entity_ids = list(self._entity_dicts.keys())
        self._entity_row_map = {eid: i for i, eid in enumerate(self._row_entity_ids)}
        self._build_adjacency_indexes()
        self._build_secondary_row_indexes()
        self._rel_count_compacted = self._rel_table.num_rows

        # Free Phase-2 state (authoritative copy now lives in the mmap'd files)
        self._entity_dicts = {}
        self._rel_dicts = []
        self._by_file = {}
        self._by_type = {}
        self._rels_by_endpoint = {}
        self._rel_id_to_idx = {}
        # Column handles cached for O(1) row decode (avoids per-call
        # table.column(name) lookups on the random-access hot path).
        self._entity_columns = {
            name: self._entity_table.column(name) for name in ENTITY_ARROW_SCHEMA.names
        }
        self._rel_columns = {
            name: self._rel_table.column(name) for name in REL_ARROW_SCHEMA.names
        }
        self._compacted = True

        LOGGER.info(
            "arrow_graph_compacted",
            entities=len(self._row_entity_ids),
            relationships=self._rel_count_compacted,
            staging_dir=str(self._staging_dir),
        )

    def _build_adjacency_indexes(self) -> None:
        """Build CSR (by source entity row) / CSC (by target entity row) indexes.

        ``indices`` store *relationship row indices* so one structure serves
        both ``neighbors()`` and ``get_rels_by_endpoint()``. Rels whose
        endpoint is not an entity row are kept in ``_external_out`` /
        ``_external_in`` keyed by the endpoint id.
        """
        assert self._rel_table is not None
        n_entities = len(self._row_entity_ids)
        n_rels = self._rel_table.num_rows

        # Vectorized endpoint→row lookup via pc.index_in (C++ hash join).
        # pc.index_in returns null for IDs not in the entity set; fill_null(-1)
        # restores the -1 sentinel that _csr and external-endpoint logic expect.
        entity_id_array = pa.array(self._row_entity_ids, type=pa.large_utf8())
        source_col = self._rel_table.column("source_id")
        target_col = self._rel_table.column("target_id")

        src_rows = (
            pc.fill_null(pc.index_in(source_col, entity_id_array), -1)
            .to_numpy()
            .astype(np.int64, copy=False)
        )
        tgt_rows = (
            pc.fill_null(pc.index_in(target_col, entity_id_array), -1)
            .to_numpy()
            .astype(np.int64, copy=False)
        )
        rel_rows = np.arange(n_rels, dtype=np.int64)

        def _csr(entity_rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
            valid = entity_rows >= 0
            keys = entity_rows[valid]
            rows = rel_rows[valid]
            order = np.argsort(keys, kind="stable")
            counts = np.bincount(keys, minlength=n_entities)
            offsets = np.zeros(n_entities + 1, dtype=np.int64)
            np.cumsum(counts, out=offsets[1:])
            return offsets, rows[order]

        self._csr_offsets, self._csr_indices = _csr(src_rows)
        self._csc_offsets, self._csc_indices = _csr(tgt_rows)

        # External endpoints: collect IDs where row index is -1.
        # Use Arrow take() to extract only the external IDs, avoiding
        # full to_pylist() of the source/target columns.
        external_out: dict[str, list[int]] = {}
        external_in: dict[str, list[int]] = {}
        ext_src_mask = src_rows < 0
        if ext_src_mask.any():
            ext_indices = rel_rows[ext_src_mask]
            ext_src_ids = source_col.take(
                pa.array(ext_indices, type=pa.int64())
            ).to_pylist()
            for i, eid in zip(ext_indices, ext_src_ids):
                external_out.setdefault(eid, []).append(int(i))
        ext_tgt_mask = tgt_rows < 0
        if ext_tgt_mask.any():
            ext_indices = rel_rows[ext_tgt_mask]
            ext_tgt_ids = target_col.take(
                pa.array(ext_indices, type=pa.int64())
            ).to_pylist()
            for i, eid in zip(ext_indices, ext_tgt_ids):
                external_in.setdefault(eid, []).append(int(i))
        self._external_out = external_out
        self._external_in = external_in

    def _build_secondary_row_indexes(self) -> None:
        assert self._entity_table is not None
        # Dictionary-encoded columns: iterate integer codes and decode only
        # the unique dictionary values once, avoiding 45k+ Python string
        # allocations from to_pylist().
        file_col = self._entity_table.column("file").combine_chunks()
        type_col = self._entity_table.column("entity_type").combine_chunks()

        file_dict = file_col.dictionary.to_pylist()
        type_dict = type_col.dictionary.to_pylist()
        file_codes = file_col.indices.to_numpy()
        type_codes = type_col.indices.to_numpy()

        by_file: dict[str, list[int]] = {}
        # Keyed by EntityType.name (string), unlike Phase-2 _by_type which is
        # keyed by EntityType enum. Lookups via entities_by_type() pass
        # entity_type.name to match.
        by_type: dict[str, list[int]] = {}
        for row, fc in enumerate(file_codes):
            # nullable=False in schema, but guard defensively
            if fc is not None:
                by_file.setdefault(file_dict[int(fc)], []).append(row)
        for row, tc in enumerate(type_codes):
            if tc is not None:
                by_type.setdefault(type_dict[int(tc)], []).append(row)
        self._by_file_rows = by_file
        self._by_type_rows = by_type

    def _entity_at(self, row: int) -> Entity:
        cols = self._entity_columns
        return row_to_entity({name: col[row].as_py() for name, col in cols.items()})

    def _rel_at(self, row: int) -> Relationship:
        cols = self._rel_columns
        return row_to_rel({name: col[row].as_py() for name, col in cols.items()})

    def _csr_slice(
        self, offsets: np.ndarray, indices: np.ndarray, entity_row: int
    ) -> list[int]:
        start = int(offsets[entity_row])
        end = int(offsets[entity_row + 1])
        return [int(i) for i in indices[start:end]]

    def _iter_entities(self) -> Iterator[Entity]:
        """Iterate all entities, using chunked batch decode when compacted."""
        self._ensure_phase2()
        if self._compacted:
            assert self._entity_table is not None
            for batch in self._entity_table.to_batches():
                for row in batch.to_pylist():
                    yield row_to_entity(row)
        else:
            yield from self._entity_dicts.values()

    def _iter_relationships(self) -> Iterator[Relationship]:
        self._ensure_phase2()
        if self._compacted:
            assert self._rel_table is not None
            # Chunked batch decode avoids materializing the entire table at
            # once, bounding peak RSS on very large graphs.
            for batch in self._rel_table.to_batches():
                for row in batch.to_pylist():
                    yield row_to_rel(row)
        else:
            yield from self._rel_dicts

    def _rel_count(self) -> int:
        self._ensure_phase2()
        if self._compacted:
            return self._rel_count_compacted
        return len(self._rel_dicts)

    def get_entity(self, entity_id: str) -> Entity | None:
        self._ensure_phase2()
        if self._compacted:
            cached = self._entity_cache.get(entity_id)
            if cached is not None:
                return cached
            row = self._entity_row_map.get(entity_id)
            if row is None:
                return None
            entity = self._entity_at(row)
            # Bounded LRU cache: repeated get_entity on the same ids is
            # common in BSGMap build / persistence (2x per relationship).
            # Evict the least-recently-used entry when the cap is reached,
            # avoiding full cache thrashing on workloads with >8192 entities.
            if len(self._entity_cache) >= 8192:
                self._entity_cache.popitem(last=False)
            self._entity_cache[entity_id] = entity
            return entity
        return self._entity_dicts.get(entity_id)
