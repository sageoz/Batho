"""Compaction: flush in-memory row buffers → sorted Arrow IPC File format.

Two-phase design:
  Phase 1 (bulk-insert): rows accumulate in memory buffers.
  Phase 2 (compact):     buffers → RecordBatch → sort → write plain IPC File
                         to final .ipc files (mmap-readable, zero-copy).

IPC File format is chosen for at-rest compacted files because:
  - Supports random access and memory-mapping (zero-copy reads)
  - No decompression overhead on every read
  - OS pages in only touched columns/rows

The _stream/ staging files (written during bulk-insert phase) still use
IPC Stream + zstd since they are append-friendly and transient (deleted
after compact()).
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.ipc as ipc
import zstandard as zstd

from ..durability import atomic_replace
from .schemas import (
    DANGLING_SCHEMA,
    ENTITIES_SCHEMA,
    RELATIONSHIPS_SCHEMA,
)

# ---------------------------------------------------------------------------
# Row-tuple → pa.Table builders (single source of schema column order/types)
# ---------------------------------------------------------------------------


def _rows_to_table(rows: list[tuple[Any, ...]], schema: pa.Schema) -> pa.Table:
    """Build a pa.Table from positional row tuples matching *schema* order."""
    if not rows:
        arrays = [pa.array([], type=field.type) for field in schema]
    else:
        row_width = len(rows[0])
        if row_width != len(schema):
            raise ValueError(
                f"Row width {row_width} does not match schema width {len(schema)}"
            )
        arrays = [
            pa.array([row[index] for row in rows], type=field.type)
            for index, field in enumerate(schema)
        ]
    return pa.table(arrays, schema=schema)


def rows_to_entities_table(rows: list[tuple[Any, ...]]) -> pa.Table:
    return _rows_to_table(rows, ENTITIES_SCHEMA)


def rows_to_relationships_table(rows: list[tuple[Any, ...]]) -> pa.Table:
    return _rows_to_table(rows, RELATIONSHIPS_SCHEMA)


def rows_to_dangling_table(rows: list[tuple[Any, ...]]) -> pa.Table:
    return _rows_to_table(rows, DANGLING_SCHEMA)


# ---------------------------------------------------------------------------
# Plain IPC File helpers (at-rest compacted files: bsg/current/*.ipc)
# ---------------------------------------------------------------------------


def write_ipc(table: pa.Table, path: Path) -> None:
    """Write a PyArrow Table to a plain Arrow IPC File (mmap-readable)."""
    tmp = path.with_suffix(".ipc.tmp")
    with ipc.new_file(tmp, table.schema) as writer:
        writer.write_table(table)
    atomic_replace(tmp, path)


def read_ipc(path: Path) -> pa.Table:
    """Read a plain Arrow IPC File via memory-map (zero-copy)."""
    with pa.memory_map(str(path), "r") as mmap:
        with ipc.open_file(mmap) as reader:
            return reader.read_all()


def read_ipc_columns(path: Path, columns: list[str]) -> pa.Table:
    """Read specific columns from a plain Arrow IPC File via memory-map."""
    with pa.memory_map(str(path), "r") as mmap:
        with ipc.open_file(mmap) as reader:
            return reader.read_all().select(columns)


# ---------------------------------------------------------------------------
# IPC Stream + zstd helpers (transient _stream/ staging files only)
# ---------------------------------------------------------------------------


def _write_stream_zst(table: pa.Table, path: Path) -> None:
    """Write a PyArrow Table to a zstd-compressed IPC Stream (for _stream/ staging)."""
    buf = io.BytesIO()
    with ipc.new_stream(buf, table.schema) as writer:
        writer.write_table(table)
    cctx = zstd.ZstdCompressor(level=3)
    compressed = cctx.compress(buf.getvalue())
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(compressed)
    atomic_replace(tmp, path)


def _read_stream_zst(path: Path) -> pa.Table:
    """Read a zstd-compressed IPC Stream file (for _stream/ staging)."""
    dctx = zstd.ZstdDecompressor()
    raw = dctx.decompress(path.read_bytes())
    return ipc.open_stream(io.BytesIO(raw)).read_all()


# ---------------------------------------------------------------------------
# Compact functions — produce plain .ipc files
# ---------------------------------------------------------------------------


def compact_entity_dict(rows: list[tuple[Any, ...]], path: Path) -> None:
    """Compact entity_dict rows → entity_dict.ipc (plain IPC File)."""
    if not rows:
        tbl = pa.table(
            {
                "id": pa.array([], type=pa.int64()),
                "val": pa.array([], type=pa.large_utf8()),
            }
        )
    else:
        ids, vals = zip(*rows)
        tbl = pa.table(
            {
                "id": pa.array(ids, type=pa.int64()),
                "val": pa.array(vals, type=pa.large_utf8()),
            }
        )
    write_ipc(tbl, path)


def compact_entities(rows: list[tuple[Any, ...]], path: Path) -> None:
    """Compact entities rows → entities.ipc, sorted by (entity_name, entity_type)."""
    tbl = rows_to_entities_table(rows)
    if tbl.num_rows > 0:
        import pyarrow.compute as pc

        sort_tbl = pa.table(
            {
                "entity_name": tbl.column("entity_name").cast(pa.utf8()),
                "entity_type": tbl.column("entity_type").cast(pa.utf8()),
            }
        )
        sort_indices = pc.sort_indices(
            sort_tbl,
            sort_keys=[("entity_name", "ascending"), ("entity_type", "ascending")],
        )
        tbl = tbl.take(sort_indices)
    write_ipc(tbl, path)


def compact_relationships(rows: list[tuple[Any, ...]], path: Path) -> None:
    """Compact relationships rows → relationships.ipc (plain IPC File)."""
    write_ipc(rows_to_relationships_table(rows), path)


def compact_dangling(rows: list[tuple[Any, ...]], path: Path) -> None:
    """Compact dangling_references rows → dangling.ipc (plain IPC File)."""
    write_ipc(rows_to_dangling_table(rows), path)


def write_empty_dangling(path: Path) -> None:
    """Write an empty dangling table (after resolution is complete)."""
    compact_dangling([], path)
