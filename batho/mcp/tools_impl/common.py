"""batho/mcp/tools_impl/common.py — shared legacy tool helpers"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any

import pyarrow.compute as pc

from batho.mcp._support import (
    canonicalize_input_path,
    file_paths_map,
)
from batho.mcp.entity_resolution import get_resolver
from batho.mcp.metadata import (
    DEFAULT_MAX_METADATA_VALUE_CHARS,
    NodeProjection,
    project_metadata,
)
from batho.mcp.search_ranking import rank_hits
from batho.mcp.tools_impl.response_cap import _json_default
from batho.modules.storage.arrow_bundle.paths import batho_lock_path
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError

LOGGER = get_logger(__name__, component="mcp.tools.common")


def _project_path_entry(
    entry: dict[str, Any], projection: NodeProjection | None
) -> dict[str, Any]:
    """Project a trace_path entry, retaining structural ids/relations."""
    if projection is None:
        return entry
    out: dict[str, Any] = {
        "entity_id": entry.get("entity_id", ""),
        "relation_type": entry.get("relation_type", ""),
    }
    if "direction" in entry:
        out["direction"] = entry["direction"]
    wanted = set(projection.fields)
    if "name" in wanted and "name" in entry:
        out["name"] = entry["name"]
    if ("metadata" in wanted or projection.metadata_keys) and "metadata" in entry:
        meta = entry.get("metadata") or {}
        if projection.metadata_keys:
            meta = {k: v for k, v in meta.items() if k in set(projection.metadata_keys)}
        out["metadata"] = meta
    if "metadata_truncated" in wanted and "metadata_truncated" in entry:
        out["metadata_truncated"] = entry["metadata_truncated"]
    return out


def _as_dict(obj: Any) -> dict:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        data = {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    elif isinstance(obj, dict):
        data = obj
    else:
        return {}
    try:
        return json.loads(json.dumps(data, default=_json_default))
    except (TypeError, ValueError):
        return {}


def _repo_lock_path(root_path: str) -> Path:
    """Return the cross-process lock file path for a repo root."""
    return batho_lock_path(root_path)


def _with_repo_lock(root_path: str, fn: Any) -> Any:
    """Run ``fn`` while holding the cross-process InterProcessLock for ``root_path``.

    This serializes mutating operations (gc/load/fix) against both manual tool
    calls and the watcher engine's auto-patch, preventing interleaved writes to
    the same artifact. ``run_build`` and ``run_patch`` acquire this lock
    internally, so callers should NOT wrap those two in this helper.
    """
    from batho.utils.file_io import InterProcessLock

    lock_path = _repo_lock_path(root_path)
    # Ensure the .batho directory exists so the lock file can be created. This
    # matters for batho_load, where the target repo may not yet have a .batho/
    # directory (load is what creates it).
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with InterProcessLock(lock_path):
        return fn()


def _resolve_entity_id(name_or_id: str, reader: BathoBundleReader) -> str | list[dict]:
    """Resolve an entity query to a concrete entity_id.

    Tries exact entity_id match first, then a dotted-path→module lookup,
    then exact name match. Contextual stubs are excluded from the name
    fallback unless nothing else matches — stub display names repeat the
    dotted reference and drown the real definition.
    Returns the entity_id string if uniquely resolved, or a list of candidate
    dicts (with entity_id, name, type, file) for disambiguation if multiple
    name matches exist. Returns an empty list if no match.
    """
    agent_table = reader.read_table("agent_views")
    if agent_table.num_rows == 0:
        return []

    # Try exact entity_id match first
    mask = pc.equal(agent_table.column("entity_id"), name_or_id)
    matched = agent_table.filter(mask)
    if matched.num_rows > 0:
        return name_or_id

    # Dotted-path lookup: `pkg.mod.Name` → module index → name in that file.
    # Runs before the flat-name fallback so FQN-shaped queries never land on
    # stub display names.
    if "." in name_or_id:
        resolver = get_resolver(reader)
        dotted_id = resolver.resolve_dotted(name_or_id)
        if dotted_id:
            return dotted_id

    name_col = agent_table.column("name")
    eid_col = agent_table.column("entity_id")
    not_stub = pc.invert(pc.starts_with(eid_col, "unresolved:"))
    name_mask = pc.and_(pc.equal(name_col, name_or_id), not_stub)
    name_matched = agent_table.filter(name_mask)
    if name_matched.num_rows == 0:
        # Parameter-hash alias: `rank_hits` should find `rank_hits_[01f6f3]`.
        alias_pattern = "^" + re.escape(name_or_id) + r"_\[[a-fA-F0-9]+\]$"
        alias_matched = agent_table.filter(
            pc.and_(pc.match_substring_regex(name_col, alias_pattern), not_stub)
        )
        if alias_matched.num_rows > 0:
            name_matched = alias_matched
    if name_matched.num_rows == 0:
        # Last resort: stub-only matches (provenance surfaces), ranked the
        # same way but never mixed with real definitions.
        stub_matched = agent_table.filter(
            pc.and_(
                pc.equal(name_col, name_or_id),
                pc.starts_with(eid_col, "unresolved:"),
            )
        )
        if stub_matched.num_rows == 0:
            return []
        name_matched = stub_matched
    if name_matched.num_rows == 1:
        return name_matched.to_pylist()[0].get("entity_id", "")

    # Multiple matches — synthesized MODULE entities are deprioritized: a file
    # named `helper.py` collides with the `helper()` function it defines, and
    # callers naming a symbol almost always mean the callable. When dropping
    # MODULE rows leaves exactly one candidate, resolve to it silently.
    rows = name_matched.to_pylist()
    non_module = [r for r in rows if r.get("entity_type") != "MODULE"]
    if len(non_module) == 1:
        return non_module[0].get("entity_id", "")

    file_paths = file_paths_map(reader)
    # T8: disambiguation candidates ranked by the same deterministic scorer
    # as search_entities — real code definitions first.
    return [
        {
            "entity_id": r.get("entity_id", ""),
            "name": r.get("name", ""),
            "type": r.get("entity_type", ""),
            "file": file_paths.get(r.get("file_id", -1), ""),
            "score": score,
        }
        for r, score in rank_hits(rows, name_or_id, file_paths)
    ]


def _confine_decisions_path(root: Path, decisions_path: str) -> Path:
    from batho.modules.agent_layer import decisions_dir

    root_resolved = root.resolve()
    lexical_allowed = decisions_dir(root)
    allowed_dir = lexical_allowed.resolve()
    try:
        allowed_dir.relative_to(root_resolved)
    except ValueError as exc:
        raise PathSecurityError(
            "decisions_path must be inside .batho/agent/decisions/"
        ) from exc
    try:
        canonical = canonicalize_input_path(decisions_path, allow_absolute=True)
        candidate = Path(canonical)
        if not candidate.is_absolute():
            candidate = root_resolved / candidate
        resolved = candidate.resolve()
        resolved.relative_to(allowed_dir)
        if resolved == allowed_dir:
            raise ValueError("decisions_path must name a file, not the directory")
    except (PathSecurityError, ValueError) as exc:
        raise PathSecurityError(
            "decisions_path must be inside .batho/agent/decisions/"
        ) from exc
    return resolved


def _changelog_with_paths(
    reader: BathoBundleReader, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not rows:
        return rows
    needs_join = [row for row in rows if not row.get("file_path")]
    if not needs_join:
        return rows
    path_by_id: dict[int, str] = {
        row.get("file_id"): path
        for path, row in reader.get_all_file_tracking().items()
        if row.get("file_id") is not None
    }
    for row in needs_join:
        row["file_path"] = path_by_id.get(row.get("file_id"), "")
    return rows


def build_node_dict_simple(
    row: dict,
    file_paths: dict[int, str],
    *,
    include_metadata: bool = False,
    metadata_keys: list[str] | None = None,
    max_metadata_value_chars: int = DEFAULT_MAX_METADATA_VALUE_CHARS,
) -> dict:

    node = {
        "id": row.get("entity_id", ""),
        "name": row.get("name", ""),
        "type": row.get("entity_type", ""),
        "file": file_paths.get(row.get("file_id", -1), ""),
        "start_line": row.get("start_line"),
        "end_line": row.get("end_line"),
    }
    if include_metadata:
        meta, truncated = project_metadata(
            row.get("metadata_json"),
            include_metadata=True,
            metadata_keys=metadata_keys,
            max_metadata_value_chars=max_metadata_value_chars,
        )
        node["metadata"] = meta
        if truncated:
            node["metadata_truncated"] = truncated
    return node
