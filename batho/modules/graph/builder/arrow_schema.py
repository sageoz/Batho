"""batho/modules/graph/builder/arrow_schema.py — Arrow IPC schema and row conversion.

Single owner for ArrowGraph's entity/relationship schemas, lossless row
converters, and explicit array/batch builders (dictionary-encoded columns
cannot be built from ``from_pylist``).
"""

from __future__ import annotations

import json
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from batho.core.schemas import (
    Entity,
    EntityType,
    Relationship,
    RelationshipType,
    SymbolRole,
)

ENTITY_ARROW_SCHEMA = pa.schema(
    [
        pa.field("entity_id", pa.large_utf8(), nullable=False),
        pa.field("name", pa.utf8(), nullable=False),
        # Stores EntityType.name (dictionary-encoded).
        pa.field("entity_type", pa.dictionary(pa.int8(), pa.utf8()), nullable=False),
        pa.field("file", pa.dictionary(pa.int32(), pa.large_utf8()), nullable=False),
        pa.field("start_line", pa.int32(), nullable=False),
        pa.field("end_line", pa.int32(), nullable=True),
        pa.field("start_byte", pa.int64(), nullable=True),
        pa.field("end_byte", pa.int64(), nullable=True),
        pa.field("parent_id", pa.large_utf8(), nullable=True),
        # signature, content_hash, children_order, ast_node_type, enclosing_*,
        # whitespace, is_documentation, metadata, plus any extra="allow" fields.
        pa.field("extras_json", pa.large_utf8(), nullable=True),
    ]
)

REL_ARROW_SCHEMA = pa.schema(
    [
        pa.field("rel_id", pa.large_utf8(), nullable=False),
        pa.field("source_id", pa.large_utf8(), nullable=False),
        pa.field("target_id", pa.large_utf8(), nullable=False),
        # Stores RelationshipType.name (dictionary-encoded).
        pa.field("rel_type", pa.dictionary(pa.int8(), pa.utf8()), nullable=False),
        # roles, confidence, reference/definition byte offsets, metadata.
        pa.field("extras_json", pa.large_utf8(), nullable=True),
    ]
)

# Core (explicitly columned) entity fields; everything else lands in extras_json.
_ENTITY_CORE = {
    "entity_id",
    "name",
    "entity_type",
    "file",
    "start_line",
    "end_line",
    "start_byte",
    "end_byte",
    "parent_id",
    "extras_json",
}

# model_dump() keys that must not be duplicated into extras_json:
# - "id"/"id_override": identity is carried by the entity_id column; passing
#   id_override twice to model_construct would raise TypeError.
# - "type": carried by the entity_type column (enum .name).
# - "raw_content"/"raw_bytes": the graph never carries raw content (hollow
#   topology), so no Arrow columns exist for them.
_ENTITY_EXTRAS_EXCLUDE = _ENTITY_CORE | {
    "id",
    "id_override",
    "type",
    "raw_content",
    "raw_bytes",
}

_REL_CORE = {"rel_id", "source_id", "target_id", "rel_type", "extras_json"}
_REL_EXTRAS_EXCLUDE = _REL_CORE | {"id", "type"}


def _entity_affects_structure(entity: Entity) -> bool:
    """Whether an entity can change hierarchy/structure derived indexes.

    External reference targets synthesized mid-resolution are pure annotation
    nodes: adding them must not invalidate hierarchy indexes built over
    first-party classes/modules and contextual stubs.
    """
    if entity.type not in (EntityType.EXTERNAL_SYMBOL, EntityType.UNRESOLVED):
        return True
    return entity.is_contextual_stub


# ---------------------------------------------------------------------------
# Row conversion helpers
# ---------------------------------------------------------------------------


def entity_to_row(ent: Entity) -> dict[str, Any]:
    """Convert an :class:`Entity` to an Arrow row dict (schema-aligned)."""
    dumped = ent.model_dump()  # includes metadata, signature, computed "id", etc.
    extras = {k: v for k, v in dumped.items() if k not in _ENTITY_EXTRAS_EXCLUDE}
    return {
        "entity_id": ent.id,
        "name": ent.name,
        "entity_type": ent.type.name,
        "file": ent.file,
        "start_line": ent.start_line,
        "end_line": ent.end_line,
        "start_byte": ent.start_byte,
        "end_byte": ent.end_byte,
        "parent_id": ent.parent_id,
        "extras_json": json.dumps(extras, default=str),
    }


def row_to_entity(row: dict[str, Any]) -> Entity:
    """Reconstruct an :class:`Entity` from an Arrow row dict (lossless)."""
    extras_json = row.get("extras_json")
    extras = json.loads(extras_json) if extras_json else {}
    return Entity.model_construct(
        id_override=row["entity_id"],
        name=row["name"],
        type=EntityType[row["entity_type"]],
        file=row["file"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        start_byte=row["start_byte"] or 0,
        end_byte=row["end_byte"] or 0,
        parent_id=row["parent_id"],
        raw_content=None,
        raw_bytes=None,
        **extras,
    )


def rel_to_row(rel: Relationship) -> dict[str, Any]:
    """Convert a :class:`Relationship` to an Arrow row dict (schema-aligned)."""
    dumped = rel.model_dump()
    extras = {k: v for k, v in dumped.items() if k not in _REL_EXTRAS_EXCLUDE}
    return {
        "rel_id": rel.id,
        "source_id": rel.source_id,
        "target_id": rel.target_id,
        "rel_type": rel.type.name,
        "extras_json": json.dumps(extras, default=str),
    }


def row_to_rel(row: dict[str, Any]) -> Relationship:
    """Reconstruct a :class:`Relationship` from an Arrow row dict (lossless)."""
    extras_json = row.get("extras_json")
    extras = json.loads(extras_json) if extras_json else {}
    roles = extras.get("roles")
    if roles is not None and not isinstance(roles, SymbolRole):
        extras["roles"] = SymbolRole(roles)
    return Relationship.model_construct(
        source_id=row["source_id"],
        target_id=row["target_id"],
        type=RelationshipType[row["rel_type"]],
        **extras,
    )


# ---------------------------------------------------------------------------
# RecordBatch / Table construction (explicit arrays; from_pylist cannot build
# dictionary<large_string> columns)
# ---------------------------------------------------------------------------


def _dict_array(values: list[str], target_type: pa.DataType) -> pa.Array:
    value_type = target_type.value_type
    encoded = pa.array(values, value_type).dictionary_encode()
    return pc.cast(encoded, target_type)


def _entity_arrays(rows: list[dict[str, Any]]) -> list[pa.Array]:
    return [
        pa.array([r["entity_id"] for r in rows], pa.large_utf8()),
        pa.array([r["name"] for r in rows], pa.utf8()),
        _dict_array(
            [r["entity_type"] for r in rows],
            ENTITY_ARROW_SCHEMA.field("entity_type").type,
        ),
        _dict_array([r["file"] for r in rows], ENTITY_ARROW_SCHEMA.field("file").type),
        pa.array([r["start_line"] for r in rows], pa.int32()),
        pa.array([r["end_line"] for r in rows], pa.int32()),
        pa.array([r["start_byte"] for r in rows], pa.int64()),
        pa.array([r["end_byte"] for r in rows], pa.int64()),
        pa.array([r["parent_id"] for r in rows], pa.large_utf8()),
        pa.array([r["extras_json"] for r in rows], pa.large_utf8()),
    ]


def _rel_arrays(rows: list[dict[str, Any]]) -> list[pa.Array]:
    return [
        pa.array([r["rel_id"] for r in rows], pa.large_utf8()),
        pa.array([r["source_id"] for r in rows], pa.large_utf8()),
        pa.array([r["target_id"] for r in rows], pa.large_utf8()),
        _dict_array(
            [r["rel_type"] for r in rows], REL_ARROW_SCHEMA.field("rel_type").type
        ),
        pa.array([r["extras_json"] for r in rows], pa.large_utf8()),
    ]


def _entity_batch(rows: list[dict[str, Any]]) -> pa.RecordBatch:
    return pa.RecordBatch.from_arrays(_entity_arrays(rows), schema=ENTITY_ARROW_SCHEMA)


def _rel_batch(rows: list[dict[str, Any]]) -> pa.RecordBatch:
    return pa.RecordBatch.from_arrays(_rel_arrays(rows), schema=REL_ARROW_SCHEMA)


def _estimate_row_bytes(row: dict[str, Any]) -> int:
    """Rough byte-size estimate of a row dict for flush-threshold accounting."""
    return sum(len(v) for v in row.values() if isinstance(v, str)) + 64
