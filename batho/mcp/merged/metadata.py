"""batho/mcp/merged/metadata.py — MT-7 merged read-only metadata catalog tool.

Registers ``batho_metadata`` behind the merged read-only tool profiles. The
tool exposes a deterministic key catalog over persisted ``agent_views``
metadata (counts, coverage, value types, distinct/top values, samples),
shared metadata predicate filtering, and profile-style grouping/sampling.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, _err
from batho.mcp.metadata import (
    MetadataFilterError,
    metadata_matches,
    parse_metadata,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.tools import (
    _PAGINATION_SCHEMA,
    _check_artifact_for_repo,
    _coerce_limits,
    _manifest_gen,
    _pagination_block,
    _quarantined_entity_ids,
    _resolve_repo,
    _tool_meta,
    _tool_output_schema,
)
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from batho.mcp.merged import MergedToolContext

LOGGER = get_logger(__name__, component="mcp.merged.metadata")

TOOL_NAMES = ("batho_metadata",)

MAX_LIMIT = 1000
MAX_SAMPLES = 25
MAX_KEY_TOP_VALUES = 20
GROUP_KEYS = (
    "name",
    "name_last_segment",
    "dir",
    "parent_dir",
    "type",
    "file",
)

_KEY_TOP_VALUE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"description": "Flattened metadata value."},
        "count": {"type": "integer"},
    },
    "required": ["value", "count"],
    "additionalProperties": True,
}

_KEY_SAMPLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entity_id": {"type": "string"},
        "name": {"type": "string"},
        "entity_type": {"type": "string"},
        "file": {"type": ["string", "null"]},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
        "value": {"description": "Raw metadata value for the sampled entity."},
    },
    "required": [
        "entity_id",
        "name",
        "entity_type",
        "file",
        "start_line",
        "end_line",
        "value",
    ],
    "additionalProperties": True,
}

_KEY_ENTRY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "key": {"type": "string"},
        "value_type": {
            "type": "string",
            "enum": ["string", "list", "bool", "number", "mixed"],
        },
        "count": {"type": "integer"},
        "coverage_pct": {"type": "number"},
        "distinct_count": {"type": "integer"},
        "top_values": {"type": "array", "items": _KEY_TOP_VALUE_SCHEMA},
        "samples": {"type": "array", "items": _KEY_SAMPLE_SCHEMA},
    },
    "required": ["key", "value_type", "count", "coverage_pct", "distinct_count"],
    "additionalProperties": True,
}

_GROUP_SAMPLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entity_id": {"type": "string"},
        "name": {"type": "string"},
        "entity_type": {"type": "string"},
        "file": {"type": ["string", "null"]},
        "start_line": {"type": ["integer", "null"]},
        "end_line": {"type": ["integer", "null"]},
    },
    "required": ["entity_id", "name", "entity_type", "file", "start_line", "end_line"],
    "additionalProperties": True,
}

_GROUP_ENTRY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"type": "string"},
        "count": {"type": "integer"},
        "samples": {"type": "array", "items": _GROUP_SAMPLE_SCHEMA},
    },
    "required": ["value", "count"],
    "additionalProperties": True,
}

_SECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "group_by": {"type": "string"},
        "total_matched": {"type": "integer"},
        "groups": {"type": "array", "items": _GROUP_ENTRY_SCHEMA},
        "distinct_groups": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "pagination": _PAGINATION_SCHEMA,
        "filters_applied": {"type": "object"},
    },
    "required": ["group_by", "total_matched", "groups", "distinct_groups", "truncated"],
    "additionalProperties": True,
}

_META_SECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "group_by": {"type": "string"},
        "pagination": _PAGINATION_SCHEMA,
    },
    "required": ["group_by", "pagination"],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "artifact_generation": {"type": "integer"},
        "rows_total": {"type": "integer"},
        "rows_scanned": {"type": "integer"},
        "key_catalog": {"type": "array", "items": _KEY_ENTRY_SCHEMA},
        "group_by": {"type": ["string", "array"]},
        "total_matched": {"type": "integer"},
        "groups": {"type": "array", "items": _GROUP_ENTRY_SCHEMA},
        "distinct_groups": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "sections": {"type": "array", "items": _SECTION_SCHEMA},
        "meta": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "resolved_via": {"type": "string"},
                "artifact_generation": {"type": "integer"},
                "group_by": {"type": ["string", "array"]},
                "filters_applied": {"type": "object"},
                "samples_requested": {"type": "integer"},
                "key_top_values": {"type": "integer"},
                "pagination": _PAGINATION_SCHEMA,
                "sections": {
                    "type": "array",
                    "items": _META_SECTION_SCHEMA,
                },
                "staleness_banner": {"type": "string"},
            },
            "required": ["repo", "resolved_via", "artifact_generation"],
            "additionalProperties": True,
        },
    },
    "required": [
        "artifact_generation",
        "rows_total",
        "rows_scanned",
        "key_catalog",
        "meta",
    ],
    "additionalProperties": True,
}


def _key_sort_key(key: str) -> tuple[int, str]:
    return (0, key) if key.startswith("bsg.") else (1, key)


def _json_identity(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _value_type_of(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    return "mixed"


def _resolve_value_type(type_seen: set[str]) -> str:
    if not type_seen:
        return "mixed"
    if len(type_seen) == 1:
        return next(iter(type_seen))
    return "mixed"


def _flatten_value(value: Any) -> tuple[Any, ...]:
    if isinstance(value, list):
        return tuple(value)
    return (value,)


def _relative_file_paths(reader: Any, root: str) -> dict[int, str]:
    tracking: dict[str, Any] = {}
    try:
        tracking = reader.get_all_file_tracking() or {}
    except Exception as exc:
        LOGGER.debug(
            "metadata_file_tracking_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        tracking = {}
    if not tracking:
        try:
            table = reader._get_table("file_tracking")
            if table is not None and table.num_rows:
                for row in table.to_pylist():
                    path = row.get("file_path")
                    if isinstance(path, str):
                        tracking[path] = row
        except Exception as exc:
            LOGGER.debug(
                "metadata_file_tracking_table_unavailable",
                error_type=type(exc).__name__,
                error=str(exc),
            )
    root_norm = str(root).replace("\\", "/")
    out: dict[int, str] = {}
    for file_path, row in tracking.items():
        if not isinstance(row, dict):
            continue
        path = str(file_path).replace("\\", "/")
        if root_norm:
            if path == root_norm:
                path = ""
            elif path.startswith(root_norm + "/"):
                path = path[len(root_norm) + 1:]
        try:
            file_id = int(row.get("file_id", -1))
        except (TypeError, ValueError):
            continue
        out[file_id] = path
    return out


def _group_value(group_key: str, record: dict[str, Any]) -> str:
    name = record["name"]
    rel = record["file"]
    md = record["metadata"]
    if group_key == "name":
        return name
    if group_key == "name_last_segment":
        return name.rsplit(".", 1)[-1] if "." in name else name
    if group_key == "dir":
        rel_norm = (rel or "").replace("\\", "/")
        return rel_norm.split("/")[0] if rel_norm else "(no file)"
    if group_key == "parent_dir":
        rel_norm = (rel or "").replace("\\", "/")
        return rel_norm.rsplit("/", 1)[0] if "/" in rel_norm else "(root)"
    if group_key == "file":
        return rel or "(no file)"
    if group_key == "type":
        return record["entity_type"]
    if group_key.startswith("metadata:"):
        key = group_key.split(":", 1)[1]
        return "(missing)" if key not in md else str(md.get(key))
    return "(unknown)"


def _group_sample(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "entity_id": record["entity_id"],
        "name": record["name"],
        "entity_type": record["entity_type"],
        "file": record["file"],
        "start_line": record["start_line"],
        "end_line": record["end_line"],
    }


def _build_section(
    group_key: str,
    records: list[dict[str, Any]],
    *,
    samples: int,
    limit: int,
    offset: int,
    filters_applied: dict[str, Any] | None = None,
    include_pagination: bool = True,
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    sample_buckets: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        value = _group_value(group_key, record)
        counts[value] = counts.get(value, 0) + 1
        if samples > 0:
            bucket = sample_buckets.setdefault(value, [])
            if len(bucket) < samples:
                bucket.append(_group_sample(record))
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    distinct_groups = len(ordered)
    page = ordered[offset : offset + limit]
    pagination = _pagination_block(
        limit=limit,
        offset=offset,
        total=distinct_groups,
        returned=len(page),
    )
    groups_out: list[dict[str, Any]] = []
    for value, count in page:
        entry: dict[str, Any] = {"value": value, "count": count}
        if samples > 0:
            entry["samples"] = sample_buckets.get(value, [])
        groups_out.append(entry)
    section: dict[str, Any] = {
        "group_by": group_key,
        "total_matched": len(records),
        "groups": groups_out,
        "distinct_groups": distinct_groups,
        "truncated": bool(pagination["truncated"]),
    }
    if include_pagination:
        section["pagination"] = pagination
    if filters_applied is not None:
        section["filters_applied"] = filters_applied
    return section


def _markdown_summary(structured: dict[str, Any]) -> str:
    rows_scanned = structured["rows_scanned"]
    rows_total = structured["rows_total"]
    lines = [
        f"## Metadata catalog — {rows_scanned} of {rows_total} rows scanned",
        "",
    ]
    catalog = structured.get("key_catalog") or []
    if catalog:
        for entry in catalog:
            suffix = ""
            if "top_values" in entry and entry["top_values"]:
                top = ", ".join(
                    f"{json.dumps(item['value'], sort_keys=True, ensure_ascii=False)}:{item['count']}"
                    for item in entry["top_values"][:3]
                )
                suffix = f" top=[{top}]"
            lines.append(
                f"- {entry['key']} ({entry['value_type']}): count={entry['count']} "
                f"coverage={entry['coverage_pct']}% distinct={entry['distinct_count']}{suffix}"
            )
    else:
        lines.append("- (no metadata keys matched)")
    if "sections" in structured:
        for section in structured["sections"]:
            lines.append("")
            lines.append(
                f"### group_by={section['group_by']} — {len(section['groups'])} of "
                f"{section['distinct_groups']} groups (matched {section['total_matched']})"
            )
            for group in section["groups"][:10]:
                lines.append(f"  - {group['value']}: {group['count']}")
    elif "groups" in structured:
        lines.append("")
        lines.append(
            f"### group_by={structured.get('group_by')} — {len(structured['groups'])} of "
            f"{structured.get('distinct_groups', 0)} groups (matched {structured.get('total_matched', 0)})"
        )
        for group in structured["groups"][:10]:
            lines.append(f"  - {group['value']}: {group['count']}")
    return "\n".join(lines)


def register(app: FastMCP, ctx: MergedToolContext) -> None:
    if "batho_metadata" not in ctx.allowed_names:
        return

    registry = ctx.registry
    default_root = ctx.default_root
    limits_obj = _coerce_limits(ctx.limits)

    @app.tool(
        title="Batho Metadata",
        output_schema=_tool_output_schema(SCHEMA),
        meta=_tool_meta("refinement", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_metadata(
        repo: str | None = None,
        keys: list[str] | None = None,
        group_by: str | list[str] | None = None,
        metadata_filters: list[dict[str, Any]] | None = None,
        samples: int = 0,
        include_quarantined: bool = False,
        limit: int = 100,
        offset: int = 0,
        key_top_values: int = 10,
    ) -> ToolResult:
        """Explore persisted entity metadata: key catalog, coverage, groups, and samples.

        Use this merged read-only tool to discover which metadata keys exist
        and how complete they are before browsing or refining. Returns a
        deterministic key catalog (counts, coverage, value types, distinct and
        top values, optional samples), filtered by shared metadata predicates
        and optionally grouped by profile-style entity keys. DO NOT use for
        raw table reads (read_artifact_table), single-entity lookup
        (get_entity), or graph traversal (graph_query).
        """
        if isinstance(samples, bool) or not isinstance(samples, int) or samples < 0 or samples > MAX_SAMPLES:
            return _err(
                "samples must be an integer between 0 and 25.",
                error_type=CLIENT_ERROR,
                hint="Use samples=3 (default 0 = no samples).",
            )
        if (
            isinstance(key_top_values, bool)
            or not isinstance(key_top_values, int)
            or key_top_values < 0
            or key_top_values > MAX_KEY_TOP_VALUES
        ):
            return _err(
                "key_top_values must be an integer between 0 and 20.",
                error_type=CLIENT_ERROR,
                hint="Use key_top_values=10 (default) or 0 to omit top values.",
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return _err(
                "limit must be an integer between 1 and 1000.",
                error_type=CLIENT_ERROR,
                hint="Use limit=100 (default, max 1000).",
            )
        limit = min(limit, MAX_LIMIT)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return _err(
                "offset must be a non-negative integer.",
                error_type=CLIENT_ERROR,
                hint="Use offset=0 for the first page.",
            )

        try:
            keys = validate_metadata_keys(keys)
        except ValueError as exc:
            return _err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="keys must be a list of non-empty metadata key strings.",
            )
        if keys is not None and len(keys) > limits_obj.max_filter_list:
            return _err(
                f"Parameter 'keys' exceeds max_filter_list cap of {limits_obj.max_filter_list} ({len(keys)} supplied).",
                error_type=CLIENT_ERROR,
                hint=f"Reduce 'keys' to at most {limits_obj.max_filter_list} entries (config: mcp.limits.max_filter_list).",
            )

        valid_groups = GROUP_KEYS

        def _bad_group_key(key: Any) -> bool:
            if not isinstance(key, str) or not key:
                return True
            if key.startswith("metadata:"):
                return not bool(key.split(":", 1)[1])
            return key not in valid_groups

        group_keys: list[str] | None = None
        if group_by is not None:
            if isinstance(group_by, list):
                if not group_by or len(group_by) > 6:
                    return _err(
                        "group_by list must contain 1-6 keys.",
                        error_type=CLIENT_ERROR,
                        hint=f"Allowed keys: {list(valid_groups)} or 'metadata:<key>'.",
                    )
                bad = [key for key in group_by if _bad_group_key(key)]
                if bad:
                    return _err(
                        f"Unknown group_by keys: {bad}.",
                        error_type=CLIENT_ERROR,
                        hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                    )
                group_keys = list(group_by)
            elif isinstance(group_by, str):
                if _bad_group_key(group_by):
                    return _err(
                        f"Unknown group_by '{group_by}'.",
                        error_type=CLIENT_ERROR,
                        hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                    )
                group_keys = [group_by]
            else:
                return _err(
                    "group_by must be a string or a list of 1-6 strings.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed keys: {list(valid_groups)} or 'metadata:<key>'.",
                )

        try:
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits_obj.max_filter_list
            )
        except (ValueError, MetadataFilterError) as exc:
            return _err(
                f"Invalid metadata filter: {exc}.",
                error_type=CLIENT_ERROR,
                hint="Each filter needs {key, op, value} with op in "
                "['contains', 'contains_all', 'contains_any', 'eq', 'exists', "
                "'in', 'missing', 'neq', 'not_in'] (value required except for exists/missing).",
            )

        try:
            repo_name, reader, resolved_via = _resolve_repo(repo, default_root)
        except ValueError as exc:
            return _err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return _err(
                    artifact_err,
                    error_type=EXTERNAL_ERROR,
                    hint="Run 'batho build' first to create the artifact.",
                )

        table = reader._get_table("agent_views")
        if table.num_rows == 0:
            return _err(
                "No entities found in the artifact.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build --root <path>' first.",
            )
        rows_total = int(table.num_rows)
        try:
            artifact_generation = int(_manifest_gen(reader))
        except (TypeError, ValueError):
            artifact_generation = 0

        root_path = (
            str(Path(entry.path).resolve())
            if entry
            else str(Path(repo_name).resolve())
        )
        file_by_id = _relative_file_paths(reader, root_path)
        quarantined_ids = (
            set() if include_quarantined else _quarantined_entity_ids(table)
        )

        wanted_keys = set(keys) if keys is not None else None
        records: list[dict[str, Any]] = []
        for row in table.to_pylist():
            entity_id = str(row.get("entity_id") or "")
            if entity_id in quarantined_ids:
                continue
            metadata = parse_metadata(row.get("metadata_json"))
            if not metadata_matches(metadata, metadata_filters):
                continue
            file_id = row.get("file_id", -1)
            try:
                file_path = file_by_id.get(int(file_id))
            except (TypeError, ValueError):
                file_path = None
            records.append(
                {
                    "entity_id": entity_id,
                    "name": str(row.get("name") or ""),
                    "entity_type": str(row.get("entity_type") or "(unknown)"),
                    "file": file_path,
                    "start_line": row.get("start_line"),
                    "end_line": row.get("end_line"),
                    "metadata": metadata,
                }
            )
        rows_scanned = len(records)
        records.sort(
            key=lambda rec: (
                rec["entity_id"],
                rec["file"] or "",
                rec["start_line"] if isinstance(rec["start_line"], int) else -1,
                rec["end_line"] if isinstance(rec["end_line"], int) else -1,
            )
        )

        key_stats: dict[str, dict[str, Any]] = {}

        def _ensure_key(key: str) -> dict[str, Any]:
            stats = key_stats.get(key)
            if stats is None:
                stats = {
                    "count": 0,
                    "types": set(),
                    "top": {},
                    "representative": {},
                    "samples": [],
                }
                key_stats[key] = stats
            return stats

        for record in records:
            metadata = record["metadata"]
            for key, value in metadata.items():
                if not isinstance(key, str):
                    continue
                if wanted_keys is not None and key not in wanted_keys:
                    continue
                stats = _ensure_key(key)
                stats["count"] += 1
                stats["types"].add(_value_type_of(value))
                for element in _flatten_value(value):
                    identity = _json_identity(element)
                    stats["top"][identity] = stats["top"].get(identity, 0) + 1
                    stats["representative"].setdefault(identity, element)
                if samples > 0 and len(stats["samples"]) < samples:
                    stats["samples"].append(
                        {
                            "entity_id": record["entity_id"],
                            "name": record["name"],
                            "entity_type": record["entity_type"],
                            "file": record["file"],
                            "start_line": record["start_line"],
                            "end_line": record["end_line"],
                            "value": value,
                        }
                    )

        all_catalog_entries: list[dict[str, Any]] = []
        for key in sorted(key_stats, key=_key_sort_key):
            stats = key_stats[key]
            count = stats["count"]
            coverage_pct = (
                round(count / rows_scanned * 100, 1) if rows_scanned else 0.0
            )
            distinct_count = len(stats["top"])
            entry_out: dict[str, Any] = {
                "key": key,
                "value_type": _resolve_value_type(stats["types"]),
                "count": count,
                "coverage_pct": coverage_pct,
                "distinct_count": distinct_count,
            }
            if key_top_values > 0:
                top_items = sorted(
                    stats["top"].items(),
                    key=lambda item: (
                        -item[1],
                        _json_identity(stats["representative"][item[0]]),
                    ),
                )
                entry_out["top_values"] = [
                    {
                        "value": stats["representative"][identity],
                        "count": top_count,
                    }
                    for identity, top_count in top_items[:key_top_values]
                ]
            if samples > 0:
                entry_out["samples"] = stats["samples"]
            all_catalog_entries.append(entry_out)

        filters_applied: dict[str, Any] = {
            "keys": keys,
            "metadata_filters": metadata_filters,
            "include_quarantined": include_quarantined,
            "key_top_values": key_top_values,
        }
        meta: dict[str, Any] = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "artifact_generation": artifact_generation,
            "filters_applied": filters_applied,
            "key_top_values": key_top_values,
        }
        if samples > 0:
            meta["samples_requested"] = samples

        structured: dict[str, Any] = {
            "artifact_generation": artifact_generation,
            "rows_total": rows_total,
            "rows_scanned": rows_scanned,
        }

        if group_keys is None:
            catalog_total = len(all_catalog_entries)
            catalog_page = all_catalog_entries[offset : offset + limit]
            structured["key_catalog"] = catalog_page
            meta["pagination"] = _pagination_block(
                limit=limit,
                offset=offset,
                total=catalog_total,
                returned=len(catalog_page),
            )
        elif len(group_keys) == 1:
            group_key = group_keys[0]
            section = _build_section(
                group_key,
                records,
                samples=samples,
                limit=limit,
                offset=offset,
                filters_applied=filters_applied,
                include_pagination=False,
            )
            pagination = _pagination_block(
                limit=limit,
                offset=offset,
                total=section["distinct_groups"],
                returned=len(section["groups"]),
            )
            structured["key_catalog"] = all_catalog_entries
            structured["group_by"] = group_key
            structured["total_matched"] = section["total_matched"]
            structured["groups"] = section["groups"]
            structured["distinct_groups"] = section["distinct_groups"]
            structured["truncated"] = section["truncated"]
            meta["group_by"] = group_key
            meta["pagination"] = pagination
        else:
            sections: list[dict[str, Any]] = []
            meta_sections: list[dict[str, Any]] = []
            for group_key in group_keys:
                section = _build_section(
                    group_key,
                    records,
                    samples=samples,
                    limit=limit,
                    offset=offset,
                    filters_applied=filters_applied,
                    include_pagination=True,
                )
                sections.append(section)
                meta_sections.append(
                    {
                        "group_by": group_key,
                        "pagination": section["pagination"],
                    }
                )
            structured["key_catalog"] = all_catalog_entries
            structured["sections"] = sections
            meta["group_by"] = group_keys
            meta["sections"] = meta_sections

        structured["meta"] = meta
        result = ToolResult(
            content=[TextContent(type="text", text=_markdown_summary(structured))],
            structured_content=structured,
        )
        return result
