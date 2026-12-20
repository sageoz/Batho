"""batho/mcp/merged/file.py — merged read-only file dossier tool (MT-4)."""

from __future__ import annotations

import json
from typing import Any

import pyarrow as pa
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.core.schemas import INVERSE_TO_FORWARD
from batho.mcp.entity_resolution import (
    KIND_EXTERNAL_PACKAGE,
    KIND_EXTERNAL_STDLIB,
    KIND_EXTERNAL_UNRESOLVED,
    external_ref_root,
    get_resolver,
    is_unresolved,
    redirect_endpoint,
)
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR
from batho.mcp.graph_builder import (
    build_edge_dict,
    build_node_dict,
    format_file_connectivity,
    normalize_legacy_rel_rows,
    select_storage_row,
    truncate_to_budget,
)
from batho.mcp.metadata import (
    MetadataFilterError,
    project_node,
    validate_metadata_keys,
)
from batho.mcp.search_ranking import language_for_path
from batho.mcp.tools import (
    _coerce_limits,
    _err,
    _manifest_gen,
    _mark_schema,
    _pagination_block,
    _resolve_field_projection,
    _resolve_repo,
    _tool_meta,
    _tool_output_schema,
)
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import PathSecurityError, _canonicalize_untrusted_path

LOGGER = get_logger(__name__, component="mcp.merged.file")

TOOL_NAMES: tuple[str, ...] = ("batho_file",)

MAX_ENTITIES = 2000
MAX_SUFFIX_MATCHES = 5
_VALID_DIRECTIONS = frozenset({"both", "incoming", "outgoing"})
_VALID_RESPONSE_FORMATS = frozenset({"concise", "detailed"})
_MANIFEST_KEYS: tuple[str, ...] = (
    "scope",
    "manager",
    "name",
    "version",
    "kind",
    "source_file",
    "manifest_dir",
    "language",
)

_SCHEMA_SOURCE: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {
        "raw_content": {"type": "string"},
        "original_chars": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "raw_bytes": {"type": ["integer", "null"]},
        "leading_ws": {"type": ["string", "null"]},
        "trailing_ws": {"type": ["string", "null"]},
        "ast_node_type": {"type": ["string", "null"]},
        "parent_id": {"type": ["string", "null"]},
        "start_byte": {"type": ["integer", "null"]},
        "end_byte": {"type": ["integer", "null"]},
    },
    "required": ["raw_content", "original_chars", "truncated"],
    "additionalProperties": True,
}

_SCHEMA_NODE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "type": {"type": "string"},
        "name": {"type": "string"},
        "file": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
        "signature": {"type": ["string", "null"]},
        "is_exported": {"type": "boolean"},
        "fqn": {"type": ["string", "null"]},
        "parent_id": {"type": ["string", "null"]},
        "start_byte": {"type": ["integer", "null"]},
        "end_byte": {"type": ["integer", "null"]},
        "metadata": {"type": "object"},
        "metadata_truncated": {"type": "array", "items": {"type": "string"}},
        "source": _SCHEMA_SOURCE,
    },
    "additionalProperties": True,
}

_SCHEMA_EDGE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "source": {"type": "string"},
        "target": {"type": "string"},
        "relation_type": {"type": "string"},
        "metadata": {"type": "object"},
        "roles": {"type": ["integer", "null"]},
        "confidence": {"type": ["number", "null"]},
        "source_file": {"type": "string"},
        "target_file": {"type": "string"},
        "resolution": {"type": "string"},
    },
    "required": ["source", "target", "relation_type"],
    "additionalProperties": True,
}

_SCHEMA_FILE_INFO: dict[str, Any] = {
    "anyOf": [
        {
            "type": "object",
            "properties": {
                "file_id": {"type": "integer"},
                "file_path": {"type": "string"},
                "content_hash": {"type": "string"},
                "size": {"type": "integer"},
                "updated_at": {"type": "string"},
                "language": {"type": "string"},
            },
            "required": [
                "file_id",
                "file_path",
                "content_hash",
                "size",
                "updated_at",
                "language",
            ],
            "additionalProperties": True,
        },
        {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "indexed": {"type": "boolean"},
            },
            "required": ["file_path", "indexed"],
            "additionalProperties": True,
        },
    ],
}

_SCHEMA_CONNECTIVITY: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {
        "depends_on": {"type": "array", "items": {"type": "object"}},
        "depended_on_by": {"type": "array", "items": {"type": "object"}},
        "external": {
            "type": "object",
            "properties": {
                "stdlib": {"type": "array", "items": {"type": "string"}},
                "packages": {"type": "array", "items": {"type": "string"}},
                "unresolved_count": {"type": "integer"},
            },
            "additionalProperties": True,
        },
        "stats": {"type": "object"},
    },
    "required": ["depends_on", "depended_on_by", "external", "stats"],
    "additionalProperties": True,
}

_SCHEMA_MANIFEST: dict[str, Any] = {
    "type": "object",
    "properties": {
        "scope": {"type": ["string", "null"]},
        "manager": {"type": ["string", "null"]},
        "name": {"type": ["string", "null"]},
        "version": {"type": ["string", "null"]},
        "kind": {"type": ["string", "null"]},
        "source_file": {"type": ["string", "null"]},
        "manifest_dir": {"type": ["string", "null"]},
        "language": {"type": ["string", "null"]},
    },
    "required": list(_MANIFEST_KEYS),
    "additionalProperties": True,
}

_SCHEMA_CITATION: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entity_id": {"type": "string"},
        "file": {"type": "string"},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
    },
    "required": ["entity_id", "file", "start_line", "end_line"],
    "additionalProperties": True,
}

_SCHEMA_META: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
        "file_path": {"type": "string"},
        "entities_total": {"type": "integer"},
        "entities_returned": {"type": "integer"},
        "entities_truncated": {"type": "boolean"},
        "internal_edges_count": {"type": "integer"},
        "cross_file_refs_count": {"type": ["integer", "null"]},
        "truncated": {"type": "boolean"},
        "pagination": {"type": "object"},
    },
    "required": ["repo", "resolved_via", "artifact_generation"],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "file": _SCHEMA_FILE_INFO,
        "entities": {"type": "array", "items": _SCHEMA_NODE},
        "entities_truncated": {"type": "boolean"},
        "internal_edges": {"type": "array", "items": _SCHEMA_EDGE},
        "cross_file_refs": {
            "type": ["array", "null"],
            "items": _SCHEMA_EDGE,
        },
        "connectivity": _SCHEMA_CONNECTIVITY,
        "manifest_context": {
            "type": ["array", "null"],
            "items": _SCHEMA_MANIFEST,
        },
        "citations": {"type": "array", "items": _SCHEMA_CITATION},
        "meta": _SCHEMA_META,
    },
    "required": [
        "file",
        "entities",
        "entities_truncated",
        "internal_edges",
        "cross_file_refs",
        "connectivity",
        "manifest_context",
        "citations",
        "meta",
    ],
    "additionalProperties": True,
})

FILE_OUTPUT_SCHEMA = SCHEMA


def _safe_table(reader: Any, logical_name: str) -> pa.Table:
    try:
        table = reader._get_table(logical_name)
    except Exception as exc:
        LOGGER.warning(
            "file_table_read_failed",
            table=logical_name,
            error_type=type(exc).__name__,
        )
        return pa.table({})
    if not isinstance(table, pa.Table):
        return pa.table({})
    return table


def _normalize_tracking_path(path: str | None) -> str:
    if path is None:
        return ""
    normalized = str(path).replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def _load_tracking(reader: Any) -> dict[str, dict[str, Any]]:
    try:
        raw = reader.get_all_file_tracking()
    except Exception as exc:
        LOGGER.warning(
            "file_tracking_read_failed",
            error_type=type(exc).__name__,
        )
        raw = {}
    normalized: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for path, row in raw.items():
            if not isinstance(row, dict):
                continue
            key = _normalize_tracking_path(str(path))
            if key:
                normalized.setdefault(key, row)
    if normalized:
        return normalized
    table = _safe_table(reader, "file_tracking")
    if table.num_rows == 0:
        return {}
    try:
        rows = table.to_pylist()
    except Exception:
        return {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = _normalize_tracking_path(str(row.get("file_path") or ""))
        if key:
            normalized[key] = row
    return normalized


def _suffix_matches(target: str, candidates: list[str]) -> list[str]:
    target_norm = _normalize_tracking_path(target)
    if not target_norm:
        return []
    target_lower = target_norm.lower()
    target_base = target_lower.rsplit("/", 1)[-1]
    scored: list[tuple[int, str]] = []
    for candidate in sorted(set(candidates)):
        cand_lower = candidate.lower()
        cand_base = cand_lower.rsplit("/", 1)[-1]
        if cand_lower == target_lower:
            score = 4
        elif cand_lower.endswith("/" + target_lower) or target_lower.endswith(
            "/" + cand_lower
        ):
            score = 3
        elif cand_base == target_base:
            score = 2
        elif cand_lower.endswith(target_lower) or target_lower.endswith(cand_lower):
            score = 1
        else:
            continue
        scored.append((-score, candidate))
    scored.sort()
    return [candidate for _score, candidate in scored[:MAX_SUFFIX_MATCHES]]


def _file_artifacts(
    reader: Any, fid: int, *, include_storage: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        artifacts = reader.get_file_artifacts_by_id(
            fid, include_storage=include_storage
        )
        if isinstance(artifacts, dict):
            return (
                list(artifacts.get("agent_view") or []),
                list(artifacts.get("rels_view") or []),
                list(artifacts.get("storage_view") or []),
            )
    except Exception as exc:
        LOGGER.warning(
            "file_artifacts_slice_failed",
            file_id=fid,
            error_type=type(exc).__name__,
        )

    def _filtered(logical_name: str) -> list[dict[str, Any]]:
        table = _safe_table(reader, logical_name)
        if table.num_rows == 0 or "file_id" not in table.schema.names:
            return []
        try:
            return [
                row
                for row in table.to_pylist()
                if row.get("file_id") == fid
            ]
        except Exception:
            return []

    return (
        _filtered("agent_views"),
        _filtered("rels_views"),
        _filtered("storage_views") if include_storage else [],
    )


def _manifest_context(reader: Any, file_path: str) -> list[dict[str, Any]] | None:
    table = _safe_table(reader, "workspace_manifests")
    if not table.schema.names:
        return None
    try:
        rows = table.to_pylist()
    except Exception as exc:
        LOGGER.warning(
            "file_manifests_read_failed",
            error_type=type(exc).__name__,
        )
        return None
    file_dir = (
        _normalize_tracking_path(file_path.rsplit("/", 1)[0])
        if "/" in file_path
        else "."
    )
    file_dir = file_dir or "."
    matches: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_dir = row.get("manifest_dir")
        manifest_dir = (
            _normalize_tracking_path(str(raw_dir)) if raw_dir is not None else "."
        )
        manifest_dir = manifest_dir or "."
        if (
            manifest_dir != "."
            and file_dir != manifest_dir
            and not file_dir.startswith(manifest_dir + "/")
        ):
            continue
        matches.append({key: row.get(key) for key in _MANIFEST_KEYS})
    matches.sort(
        key=lambda item: (
            -len(
                _normalize_tracking_path(str(item.get("manifest_dir") or "."))
                or "."
            ),
            str(item.get("source_file") or ""),
            str(item.get("name") or ""),
            str(item.get("scope") or ""),
            str(item.get("manager") or ""),
            str(item.get("kind") or ""),
            str(item.get("version") or ""),
            str(item.get("language") or ""),
        )
    )
    return matches


def _validate_relation_types(
    relation_types: Any,
) -> tuple[list[str] | None, ToolResult | None]:
    if relation_types is None:
        return None, None
    if not isinstance(relation_types, (list, tuple)):
        return None, _err(
            "relation_types must be a list of strings.",
            error_type=CLIENT_ERROR,
            hint="Pass relation type names like ['CALLS', 'IMPORTS'].",
        )
    normalized: list[str] = []
    for item in relation_types:
        if not isinstance(item, str) or not item.strip():
            return None, _err(
                "relation_types must contain only non-empty strings.",
                error_type=CLIENT_ERROR,
                hint="Pass relation type names like ['CALLS', 'IMPORTS'].",
            )
        upper = item.strip().upper()
        inverse = INVERSE_TO_FORWARD.get(upper)
        normalized.append(inverse.name if inverse is not None else upper)
    return sorted(set(normalized)), None


def _collect_edges(
    rels_rows: list[dict[str, Any]],
    own_ids: set[str],
    *,
    fid: int,
    file_path: str,
    resolver: Any,
    relation_types: list[str] | None,
    min_confidence: float | None,
    include_cross_file_refs: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    rows = normalize_legacy_rel_rows([dict(row) for row in rels_rows])
    if rows and resolver is not None:
        stub_cache: dict[str, str] = {}
        for row in rows:
            tid = str(row.get("target_id") or "")
            if is_unresolved(tid):
                try:
                    new_tid = redirect_endpoint(resolver, tid, stub_cache)
                except Exception:
                    new_tid = tid
                if new_tid != tid:
                    row["target_id"] = new_tid
                    try:
                        meta = json.loads(row.get("metadata_json") or "{}")
                    except (ValueError, TypeError):
                        meta = {}
                    if not isinstance(meta, dict):
                        meta = {}
                    meta["stub_id"] = tid
                    row["metadata_json"] = json.dumps(meta)

    internal: list[dict[str, Any]] = []
    cross: list[dict[str, Any]] = []
    for row in rows:
        relation_type = str(row.get("relation_type") or "")
        if relation_types and relation_type not in relation_types:
            continue
        if min_confidence is not None:
            conf = row.get("confidence")
            if (conf if conf is not None else 1.0) < min_confidence:
                continue
        edge = build_edge_dict(row, resolver=resolver)
        target = str(edge.get("target") or "")
        target_file = str(edge.get("target_file") or "")
        is_internal = target in own_ids or target_file == file_path
        if not is_internal and resolver is not None:
            try:
                if resolver.resolve(target).file_id == fid:
                    is_internal = True
            except Exception:
                pass
        if is_internal:
            internal.append(edge)
        elif include_cross_file_refs and target_file and target_file != file_path:
            cross.append(edge)

    def _edge_key(edge: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(edge.get("relation_type") or ""),
            str(edge.get("source") or ""),
            str(edge.get("target") or ""),
        )

    internal.sort(key=_edge_key)
    if not include_cross_file_refs:
        return internal, None
    cross.sort(key=_edge_key)
    return internal, cross


def _connectivity(
    file_path: str,
    file_rels: list[dict[str, Any]],
    *,
    fid: int,
    resolver: Any,
    direction: str,
    min_confidence: float | None,
    relation_types: list[str] | None,
    generation: int,
) -> dict[str, Any]:
    cross_edges: list[tuple[dict[str, Any], int, int]] = []
    if resolver is not None:
        try:
            cross_edges = list(resolver.cross_file_edges())
        except Exception as exc:
            LOGGER.warning(
                "file_connectivity_resolver_failed",
                error_type=type(exc).__name__,
            )
            cross_edges = []
    outgoing_rows = [(rel, sf, tf) for rel, sf, tf in cross_edges if sf == fid]
    incoming_rows = [(rel, sf, tf) for rel, sf, tf in cross_edges if tf == fid]
    if direction == "outgoing":
        incoming_rows = []
    elif direction == "incoming":
        outgoing_rows = []

    def _aggregate(rows: list[tuple[dict[str, Any], int, int]]) -> list[dict[str, Any]]:
        buckets: dict[str, dict[str, dict[str, Any]]] = {}
        for rel, sf, tf in rows:
            relation_type = str(rel.get("relation_type") or "")
            if relation_types and relation_type not in relation_types:
                continue
            conf = rel.get("confidence")
            effective_conf = conf if conf is not None else 1.0
            if min_confidence is not None and effective_conf < min_confidence:
                continue
            other_fid = tf if sf == fid else sf
            other_file = resolver.path_for_file(other_fid) or f"file:{other_fid}"
            cell = buckets.setdefault(other_file, {}).setdefault(
                relation_type,
                {"count": 0, "max_confidence": 0.0, "via": []},
            )
            cell["count"] += 1
            cell["max_confidence"] = max(cell["max_confidence"], effective_conf)
            via_eid = (
                rel.get("target_id", "") if sf == fid else rel.get("source_id", "")
            )
            via_name = resolver.name_for(via_eid)
            if via_name and via_name not in cell["via"]:
                cell["via"].append(via_name)
        return [
            {
                "file": other_file,
                "relations": {
                    relation_type: {
                        "count": cell["count"],
                        "max_confidence": round(cell["max_confidence"], 3),
                        "via": cell["via"],
                    }
                    for relation_type, cell in sorted(rels.items())
                },
            }
            for other_file, rels in sorted(buckets.items())
        ]

    depends_on = _aggregate(outgoing_rows)
    depended_on_by = _aggregate(incoming_rows)

    external: dict[str, Any] = {
        "stdlib": [],
        "packages": [],
        "unresolved_count": 0,
    }
    if resolver is not None:
        for rel in file_rels:
            if rel.get("relation_type") == "CONTAINS":
                continue
            raw_target = rel.get("target_id", "")
            try:
                target = resolver.resolve(raw_target)
            except Exception:
                continue
            if target.kind == KIND_EXTERNAL_STDLIB:
                root = external_ref_root(raw_target)
                if root:
                    external["stdlib"].append(root)
            elif target.kind == KIND_EXTERNAL_PACKAGE:
                root = external_ref_root(raw_target)
                if root:
                    external["packages"].append(root)
            elif target.kind == KIND_EXTERNAL_UNRESOLVED:
                external["unresolved_count"] += 1
    external["stdlib"] = sorted(set(external["stdlib"]))
    external["packages"] = sorted(set(external["packages"]))

    stats = {
        "outgoing_files": len(depends_on),
        "incoming_files": len(depended_on_by),
        "unresolved_stubs": external["unresolved_count"],
        "artifact_generation": generation,
    }
    return {
        "depends_on": depends_on,
        "depended_on_by": depended_on_by,
        "external": external,
        "stats": stats,
    }


def _render_markdown(
    file_info: dict[str, Any],
    file_path: str,
    entities: list[dict[str, Any]],
    entities_total: int,
    entities_truncated: bool,
    internal_edges: list[dict[str, Any]],
    cross_file_refs: list[dict[str, Any]] | None,
    connectivity: dict[str, Any] | None,
    manifest_context: list[dict[str, Any]] | None,
    citations: list[dict[str, Any]],
    *,
    response_format: str,
    include_external: bool,
    include_metadata: bool,
) -> str:
    lines: list[str] = [f"## File: {file_path}", ""]
    if file_info.get("indexed") is False:
        lines.append("- Indexed: false")
    else:
        lines.append(f"- File ID: {file_info.get('file_id', '')}")
        lines.append(f"- Language: {file_info.get('language', '')}")
        lines.append(f"- Size: {file_info.get('size', 0)}")
    lines.append(
        f"- Entities: {len(entities)} returned / {entities_total} total"
        + (" (truncated)" if entities_truncated else "")
    )

    lines.append("")
    lines.append(f"### Entities ({len(entities)}{'+' if entities_truncated else ''})")
    if not entities:
        lines.append("No entities.")
    else:
        limit = (
            len(entities)
            if response_format == "detailed"
            else min(len(entities), 25)
        )
        for node in entities[:limit]:
            name = node.get("name") or node.get("id") or ""
            entity_type = node.get("type") or ""
            start = node.get("start_line")
            end = node.get("end_line")
            span = ""
            if start is not None:
                span = f":{start}-{end}" if end is not None else f":{start}"
            lines.append(
                f"- {name} [{entity_type}] `{node.get('id', '')}`{span}"
            )
            metadata = node.get("metadata") or {}
            if include_metadata or metadata:
                if metadata:
                    rendered = json.dumps(
                        metadata, sort_keys=True, ensure_ascii=False, default=str
                    )
                    lines.append(f"  metadata: {rendered}")
        if limit < len(entities):
            lines.append(
                f"- ... {len(entities) - limit} more (structured payload carries all)"
            )
    if entities_truncated:
        lines.append(f"- Truncated at {MAX_ENTITIES} entities.")

    lines.append("")
    lines.append(f"### Internal Edges ({len(internal_edges)})")
    if not internal_edges:
        lines.append("No internal edges.")
    else:
        limit = (
            len(internal_edges)
            if response_format == "detailed"
            else min(len(internal_edges), 25)
        )
        for edge in internal_edges[:limit]:
            lines.append(
                f"- [{edge.get('relation_type', '')}] "
                f"`{edge.get('source', '')}` -> `{edge.get('target', '')}`"
            )
        if limit < len(internal_edges):
            lines.append(f"- ... {len(internal_edges) - limit} more")

    lines.append("")
    if cross_file_refs is None:
        lines.append("### Cross-file Refs")
        lines.append("Disabled.")
    else:
        lines.append(f"### Cross-file Refs ({len(cross_file_refs)})")
        if not cross_file_refs:
            lines.append("No cross-file references.")
        else:
            limit = (
                len(cross_file_refs)
                if response_format == "detailed"
                else min(len(cross_file_refs), 25)
            )
            for edge in cross_file_refs[:limit]:
                lines.append(
                    f"- [{edge.get('relation_type', '')}] "
                    f"`{edge.get('source', '')}` -> `{edge.get('target', '')}` "
                    f"(`{edge.get('target_file', '')}`)"
                )
            if limit < len(cross_file_refs):
                lines.append(f"- ... {len(cross_file_refs) - limit} more")

    if connectivity is not None:
        lines.append("")
        lines.append(
            format_file_connectivity(
                file_path,
                connectivity["depends_on"],
                connectivity["depended_on_by"],
                external=connectivity["external"] if include_external else None,
                stats=connectivity["stats"],
            )
        )

    lines.append("")
    lines.append("### Manifest Context")
    if manifest_context is None:
        lines.append("Unavailable (workspace_manifests table missing).")
    elif not manifest_context:
        lines.append("No matching manifests.")
    else:
        for item in manifest_context:
            version = item.get("version") or ""
            source_file = item.get("source_file") or ""
            lines.append(
                (
                    f"- `{item.get('manifest_dir')}` {item.get('manager', '')} "
                    f"{item.get('name', '')} {version} ({source_file})"
                ).rstrip()
            )

    lines.append("")
    lines.append("### Citations")
    if not citations:
        lines.append("No citations.")
    else:
        limit = (
            len(citations)
            if response_format == "detailed"
            else min(len(citations), 25)
        )
        for citation in citations[:limit]:
            lines.append(
                f"- `{citation.get('file', '')}:{citation.get('start_line')}-"
                f"{citation.get('end_line')}` (`{citation.get('entity_id', '')}`)"
            )
        if limit < len(citations):
            lines.append(f"- ... {len(citations) - limit} more")
    return "\n".join(lines)


def register(app: Any, ctx: Any) -> None:
    if "batho_file" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho File",
        output_schema=_tool_output_schema(SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_file(
        file_path: str,
        repo: str | None = None,
        include_cross_file_refs: bool = True,
        include_connectivity: bool = True,
        include_metadata: bool = True,
        metadata_keys: list[str] | None = None,
        fields: list[str] | None = None,
        direction: str = "both",
        include_external: bool = False,
        relation_types: list[str] | None = None,
        min_confidence: float | None = None,
        include_source: bool = False,
        max_source_chars: int = 4000,
        response_format: str = "concise",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get a complete read-only dossier for one tracked file.

        USE instead of chaining get_file_graph + file_connectivity when you need
        a file's entities, internal edges, cross-file references, dependency
        summary, manifest context, and citations in one call. Resolves exact
        tracked paths after normalization (rejecting traversal/absolute paths);
        missing files return FILE_NOT_FOUND with deterministic top-5 suffix
        matches. Entities include all rows in the file (stubs and quarantined
        included), sorted by start_line then entity_id and capped at 2000 with
        entities_truncated. Metadata is included by default; fields and
        metadata_keys project rows. Cross-file refs can be disabled, and
        connectivity aggregates via the endpoint resolver. manifest_context
        lists matching workspace_manifests rows (longest ancestor first).

        Args:
            file_path: Repo-relative path to the tracked file (forward slashes).
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            include_cross_file_refs: Include cross-file reference edges. Default True (null when False).
            include_connectivity: Include file-level connectivity summary. Default True.
            include_metadata: Include persisted entity metadata. Default True.
            metadata_keys: Optional subset of metadata keys to include.
            fields: Optional projection of entity node fields (or metadata.<key>).
            direction: Connectivity direction: 'both' (default), 'outgoing', or 'incoming'.
            include_external: Include stdlib/external references in markdown connectivity. Default False.
            relation_types: Optional list of relation types to include in edges/connectivity.
            min_confidence: Only include edges with confidence >= this value (0.0-1.0).
            include_source: Include source code from storage_views with spans. Default False.
            max_source_chars: Maximum source characters returned when include_source=True.
            response_format: 'concise' (default) or 'detailed'.
            max_tokens: Maximum tokens for the markdown content. Default 25000.
        """
        limits_obj = _coerce_limits(ctx.limits)

        if not isinstance(file_path, str) or not file_path.strip():
            return _err(
                "file_path must be a non-empty string.",
                error_type=CLIENT_ERROR,
                hint="Pass a repo-relative path like 'src/app.py'.",
            )
        if response_format not in _VALID_RESPONSE_FORMATS:
            return _err(
                f"Invalid response_format: '{response_format}'. Valid values: ['concise', 'detailed'].",
                error_type=CLIENT_ERROR,
                hint="Use 'concise' (default) or 'detailed'.",
            )
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
            return _err(
                "max_tokens must be a positive integer.",
                error_type=CLIENT_ERROR,
                hint="Use e.g. max_tokens=25000.",
            )
        if (
            isinstance(max_source_chars, bool)
            or not isinstance(max_source_chars, int)
            or max_source_chars < 0
        ):
            return _err(
                "max_source_chars must be a non-negative integer.",
                error_type=CLIENT_ERROR,
                hint=f"Use e.g. max_source_chars=4000 (max {limits_obj.max_source_chars}).",
            )
        if direction not in _VALID_DIRECTIONS:
            return _err(
                f"Invalid direction: '{direction}'. Valid values: ['both', 'incoming', 'outgoing'].",
                error_type=CLIENT_ERROR,
                hint="Use 'both' (default), 'incoming', or 'outgoing'.",
            )
        if min_confidence is not None:
            if isinstance(min_confidence, bool) or not isinstance(
                min_confidence, (int, float)
            ):
                return _err(
                    "min_confidence must be a number between 0.0 and 1.0.",
                    error_type=CLIENT_ERROR,
                    hint="Use e.g. min_confidence=0.7.",
                )
            if not 0.0 <= float(min_confidence) <= 1.0:
                return _err(
                    "min_confidence must be between 0.0 and 1.0.",
                    error_type=CLIENT_ERROR,
                    hint="Use e.g. min_confidence=0.7.",
                )
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            projection, eff_include_metadata, eff_metadata_keys = (
                _resolve_field_projection(fields, include_metadata, metadata_keys)
            )
        except (ValueError, MetadataFilterError) as exc:
            return _err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="metadata_keys must be a list of strings; fields must be valid node fields or metadata.<key>.",
            )
        clean_relation_types, rel_err = _validate_relation_types(relation_types)
        if rel_err is not None:
            return rel_err

        try:
            norm_fp = _canonicalize_untrusted_path(str(file_path))
            while norm_fp.startswith("./"):
                norm_fp = norm_fp[2:]
        except PathSecurityError as exc:
            return _err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="file_path must be repo-relative with forward slashes and no '..' components.",
            )
        if not norm_fp:
            return _err(
                "file_path must be a non-empty repo-relative path.",
                error_type=CLIENT_ERROR,
                hint="Pass a repo-relative path like 'src/app.py'.",
            )

        min_conf = float(min_confidence) if min_confidence is not None else None
        max_source_chars = min(max_source_chars, limits_obj.max_source_chars)

        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, ctx.default_root)
        except ValueError as exc:
            return _err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )

        tracking_table = _safe_table(reader, "file_tracking")
        if not tracking_table.schema.names:
            return _err(
                "No file tracking data found in artifact.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' to populate the artifact with tracked files.",
            )
        tracking = _load_tracking(reader)
        file_row = tracking.get(norm_fp)
        if file_row is None:
            matches = _suffix_matches(norm_fp, list(tracking.keys()))
            return _err(
                f"FILE_NOT_FOUND: no tracked file '{norm_fp}'.",
                error_type=CLIENT_ERROR,
                hint="Check the path or use one of the nearest matches.",
                details={
                    "code": "FILE_NOT_FOUND",
                    "error_code": "FILE_NOT_FOUND",
                    "file_path": norm_fp,
                    "matches": matches,
                    "nearest_matches": matches,
                },
            )
        fid = file_row.get("file_id")
        if fid is None:
            return _err(
                f"FILE_NOT_FOUND: tracked file '{norm_fp}' has no file_id.",
                error_type=CLIENT_ERROR,
                hint="Rebuild the artifact with 'batho build'.",
                details={
                    "code": "FILE_NOT_FOUND",
                    "error_code": "FILE_NOT_FOUND",
                    "file_path": norm_fp,
                    "matches": _suffix_matches(norm_fp, list(tracking.keys())),
                    "nearest_matches": _suffix_matches(norm_fp, list(tracking.keys())),
                },
            )
        try:
            fid = int(fid)
        except (TypeError, ValueError):
            return _err(
                f"Tracked file '{norm_fp}' has an invalid file_id.",
                error_type=EXTERNAL_ERROR,
                hint="Rebuild the artifact with 'batho build'.",
            )

        gen = _manifest_gen(reader)
        agent_rows, rels_rows, storage_rows = _file_artifacts(
            reader, fid, include_storage=include_source
        )

        if file_row.get("is_indexed") is False:
            file_info: dict[str, Any] = {
                "file_path": norm_fp,
                "indexed": False,
            }
        else:
            file_info = {
                "file_id": fid,
                "file_path": norm_fp,
                "content_hash": str(file_row.get("content_hash") or ""),
                "size": int(file_row.get("size") or 0),
                "updated_at": str(file_row.get("updated_at") or ""),
                "language": language_for_path(norm_fp),
            }

        sorted_rows = sorted(
            agent_rows,
            key=lambda row: (
                row.get("start_line") is None,
                row.get("start_line") if row.get("start_line") is not None else 0,
                str(row.get("entity_id") or ""),
            ),
        )
        entities_total = len(sorted_rows)
        entities_truncated = entities_total > MAX_ENTITIES
        capped_rows = sorted_rows[:MAX_ENTITIES]

        storage_by_id: dict[str, list[dict[str, Any]]] = {}
        for storage_row in storage_rows:
            if not isinstance(storage_row, dict):
                continue
            entity_id = str(storage_row.get("entity_id") or "")
            if entity_id:
                storage_by_id.setdefault(entity_id, []).append(storage_row)

        entities: list[dict[str, Any]] = []
        citations: list[dict[str, Any]] = []
        for row in capped_rows:
            entity_id = str(row.get("entity_id") or "")
            storage_row = None
            if include_source and entity_id in storage_by_id:
                storage_row = select_storage_row(storage_by_id[entity_id])
            node = build_node_dict(
                row,
                storage_row=storage_row,
                include_metadata=eff_include_metadata,
                metadata_keys=eff_metadata_keys,
                max_metadata_value_chars=limits_obj.max_metadata_value_chars,
                include_source=include_source,
                max_source_chars=max_source_chars,
            )
            node["file"] = norm_fp
            entities.append(project_node(node, projection))
            citations.append(
                {
                    "entity_id": entity_id,
                    "file": norm_fp,
                    "start_line": row.get("start_line"),
                    "end_line": row.get("end_line"),
                }
            )

        try:
            resolver = get_resolver(reader)
        except Exception as exc:
            LOGGER.warning(
                "file_resolver_unavailable",
                error_type=type(exc).__name__,
            )
            resolver = None

        own_ids = {str(row.get("entity_id") or "") for row in agent_rows}
        internal_edges, cross_file_refs = _collect_edges(
            rels_rows,
            own_ids,
            fid=fid,
            file_path=norm_fp,
            resolver=resolver,
            relation_types=clean_relation_types,
            min_confidence=min_conf,
            include_cross_file_refs=include_cross_file_refs,
        )

        connectivity = (
            _connectivity(
                norm_fp,
                rels_rows,
                fid=fid,
                resolver=resolver,
                direction=direction,
                min_confidence=min_conf,
                relation_types=clean_relation_types,
                generation=gen,
            )
            if include_connectivity
            else None
        )
        manifest_context = _manifest_context(reader, norm_fp)

        markdown = _render_markdown(
            file_info,
            norm_fp,
            entities,
            entities_total,
            entities_truncated,
            internal_edges,
            cross_file_refs,
            connectivity,
            manifest_context,
            citations,
            response_format=response_format,
            include_external=include_external,
            include_metadata=eff_include_metadata,
        )
        markdown, content_truncated = truncate_to_budget(markdown, max_tokens)

        meta: dict[str, Any] = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "artifact_generation": gen,
            "file_path": norm_fp,
            "entities_total": entities_total,
            "entities_returned": len(entities),
            "entities_truncated": entities_truncated,
            "internal_edges_count": len(internal_edges),
            "cross_file_refs_count": (
                len(cross_file_refs) if cross_file_refs is not None else None
            ),
            "pagination": _pagination_block(
                limit=MAX_ENTITIES,
                offset=0,
                total=entities_total,
                returned=len(entities),
            ),
        }
        if content_truncated:
            meta["truncated"] = True

        structured = {
            "file": file_info,
            "entities": entities,
            "entities_truncated": entities_truncated,
            "internal_edges": internal_edges,
            "cross_file_refs": cross_file_refs,
            "connectivity": connectivity,
            "manifest_context": manifest_context,
            "citations": citations,
            "meta": meta,
        }
        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
        )
