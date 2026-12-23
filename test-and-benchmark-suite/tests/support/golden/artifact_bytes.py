"""tests/golden/artifact_bytes.py — canonical artifact table bytes for determinism gates.

Builds deterministic, byte-comparable projections of the active Arrow
artifact tables. Run-log and wall-clock columns are excluded by contract:
``runs`` / ``run_artifacts`` / ``file_changelog`` are run-scoped audit logs,
``file_tracking`` keeps only stable identity/hash columns, and
``agent_views.metadata_json`` strips the run-scoped ``bsg.index_id`` nonce.
Every other metadata key — including the contextual-stub ``created_at`` that
ARCH-EXTR-003 reports — is preserved so byte comparisons fail on real
nondeterminism.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

import pyarrow as pa
import pyarrow.ipc as ipc

# Run-scoped audit/telemetry tables excluded from artifact byte comparisons.
_RUN_SCOPED_TABLES: frozenset[str] = frozenset(
    {"runs", "run_artifacts", "file_changelog", "string_dict"}
)

# Stable identity/content columns of file_tracking; mtime_ns, inode,
# last_run_uuid and updated_at are environment/run metadata.
_FILE_TRACKING_COLUMNS: tuple[str, ...] = (
    "file_id",
    "file_path",
    "content_hash",
    "size",
    "is_indexed",
    "encoding",
)

# Run-scoped metadata nonce stamped by the build orchestrator on entities.
_RUN_SCOPED_METADATA_KEYS: frozenset[str] = frozenset({"bsg.index_id"})


def _canonical_metadata_json(
    raw: Any,
    ignore_keys: frozenset[str],
) -> Any:
    if not isinstance(raw, str) or not raw:
        return raw
    try:
        doc = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if not isinstance(doc, dict):
        return raw
    for key in _RUN_SCOPED_METADATA_KEYS | ignore_keys:
        doc.pop(key, None)
    return json.dumps(doc, default=str)


def _table_to_bytes(table: pa.Table) -> bytes:
    sink = pa.BufferOutputStream()
    with ipc.new_file(sink, table.schema) as writer:
        writer.write_table(table)
    return sink.getvalue().to_pybytes()


def canonical_artifact_tables(
    artifact_dir: Path,
    *,
    ignore_metadata_keys: Iterable[str] = (),
) -> dict[str, bytes]:
    """Return canonical IPC bytes keyed by logical table name."""
    artifact_dir = Path(artifact_dir)
    meta_path = artifact_dir / "meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"artifact manifest missing: {meta_path}")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    active_files: dict[str, str] = dict(meta.get("active_files") or {})
    ignore = frozenset(str(key) for key in ignore_metadata_keys)

    tables: dict[str, bytes] = {}
    for logical in sorted(active_files):
        if logical in _RUN_SCOPED_TABLES:
            continue
        path = artifact_dir / active_files[logical]
        if not path.is_file():
            raise FileNotFoundError(f"active artifact table missing: {path}")
        table = ipc.open_file(str(path)).read_all()

        if logical == "file_tracking":
            keep = [c for c in _FILE_TRACKING_COLUMNS if c in table.column_names]
            table = table.select(keep)
        elif logical == "agent_views" and "metadata_json" in table.column_names:
            values = [
                _canonical_metadata_json(raw, ignore)
                for raw in table["metadata_json"].to_pylist()
            ]
            index = table.column_names.index("metadata_json")
            field = table.schema.field("metadata_json")
            table = table.set_column(
                index, "metadata_json", pa.array(values, type=field.type)
            )

        tables[logical] = _table_to_bytes(table)
    return tables


def repo_artifact_tables(
    repo_root: Path,
    *,
    ignore_metadata_keys: Iterable[str] = (),
) -> dict[str, bytes]:
    path = Path(repo_root) / ".batho" / "artifact"
    return canonical_artifact_tables(path, ignore_metadata_keys=ignore_metadata_keys)


def artifact_table_hashes(tables: dict[str, bytes]) -> dict[str, str]:
    return {
        name: hashlib.sha256(data).hexdigest() for name, data in sorted(tables.items())
    }


def _metadata_key_diff(left: bytes, right: bytes) -> str | None:
    """Return a concise first metadata_json key/value diff for diagnostics."""
    try:
        left_rows = ipc.open_file(pa.py_buffer(left)).read_all().to_pylist()
        right_rows = ipc.open_file(pa.py_buffer(right)).read_all().to_pylist()
    except Exception:
        return None
    for index, (left_row, right_row) in enumerate(zip(left_rows, right_rows)):
        if left_row == right_row:
            continue
        if left_row.keys() != right_row.keys():
            return f"row {index}: columns differ"
        for column in left_row:
            if left_row[column] == right_row[column]:
                continue
            if column == "metadata_json":
                try:
                    left_meta = json.loads(left_row[column]) if left_row[column] else {}
                    right_meta = (
                        json.loads(right_row[column]) if right_row[column] else {}
                    )
                except (TypeError, ValueError):
                    return f"row {index}: metadata_json differs"
                if isinstance(left_meta, dict) and isinstance(right_meta, dict):
                    keys = sorted(set(left_meta) | set(right_meta))
                    changed = [k for k in keys if left_meta.get(k) != right_meta.get(k)]
                    if changed:
                        return (
                            f"row {index}: metadata_json fields differ: "
                            + ", ".join(changed[:5])
                        )
            return f"row {index}: column {column!r} differs"
    if len(left_rows) != len(right_rows):
        return f"row count differs: {len(left_rows)} != {len(right_rows)}"
    return None


def diff_artifact_tables(
    left: dict[str, bytes],
    right: dict[str, bytes],
) -> list[str]:
    """Human-readable list of differing table bytes (empty == byte-identical)."""
    lines: list[str] = []
    for name in sorted(set(left) | set(right)):
        left_bytes = left.get(name)
        right_bytes = right.get(name)
        if left_bytes == right_bytes:
            continue
        left_hash = (
            hashlib.sha256(left_bytes).hexdigest()[:12]
            if left_bytes is not None
            else "missing"
        )
        right_hash = (
            hashlib.sha256(right_bytes).hexdigest()[:12]
            if right_bytes is not None
            else "missing"
        )
        line = f"{name}: {len(left_bytes) if left_bytes is not None else 0}B/{left_hash} != {len(right_bytes) if right_bytes is not None else 0}B/{right_hash}"
        if left_bytes is not None and right_bytes is not None:
            detail = _metadata_key_diff(left_bytes, right_bytes)
            if detail:
                line += f" ({detail})"
        lines.append(line)
    return lines
