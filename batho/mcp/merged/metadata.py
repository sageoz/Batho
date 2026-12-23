"""batho/mcp/merged/metadata.py — MT-7 merged read-only metadata catalog tool.

Registers ``batho_metadata`` behind the merged read-only tool profiles. The
tool exposes a deterministic key catalog over persisted ``agent_views``
metadata (counts, coverage, value types, distinct/top values, samples),
shared metadata predicate filtering, and profile-style grouping/sampling.
"""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp._support import (
    PAGINATION_SCHEMA,
    artifact_preflight_error,
    coerce_limits,
    manifest_gen,
    pagination_block,
    quarantined_entity_ids,
    resolve_repo_for_ctx,
    resolve_value_type,
    result_meta,
    tool_meta,
    tool_output_schema,
    value_type_of,
)
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.mcp.metadata import (
    MetadataFilterError,
    metadata_matches,
    parse_metadata,
    validate_metadata_filters,
    validate_metadata_keys,
)
from batho.mcp.status import file_paths_by_id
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

def _metadata_value_schema(description: str) -> dict[str, Any]:
    """Schema for a raw JSON metadata value (scalar, list, object, or null)."""
    item_schema: dict[str, Any] = {
        "anyOf": [
            {"type": "string"},
            {"type": "number"},
            {"type": "boolean"},
            {"type": "null"},
            {"type": "object", "additionalProperties": True},
        ]
    }
    return {
        "description": description,
        "anyOf": [
            {"type": "string"},
            {"type": "number"},
            {"type": "boolean"},
            {"type": "null"},
            {"type": "array", "items": item_schema},
            {"type": "object", "additionalProperties": True},
        ],
    }


_KEY_TOP_VALUE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": _metadata_value_schema(
            "Whole metadata value per record (lists counted as one value)."
        ),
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
        "value": _metadata_value_schema("Raw metadata value for the sampled entity."),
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
        "distinct_count": {
            "type": "integer",
            "description": "Distinct whole values across records (one value per record).",
        },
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
        "pagination": PAGINATION_SCHEMA,
        "filters_applied": {"type": "object"},
    },
    "required": ["group_by", "total_matched", "groups", "distinct_groups", "truncated"],
    "additionalProperties": True,
}

_META_SECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "group_by": {"type": "string"},
        "pagination": PAGINATION_SCHEMA,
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
                "pagination": PAGINATION_SCHEMA,
                "sections": {
                    "type": "array",
                    "items": _META_SECTION_SCHEMA,
                },
                "catalog_pagination": PAGINATION_SCHEMA,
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


def _glob_variants(pattern: str) -> list[str]:
    lowered = pattern.lower()
    if "**" in lowered:
        return [
            lowered,
            lowered.replace("**/", ""),
            lowered.replace("**/", "*/"),
        ]
    return [lowered]


def _matches_globs(value: str, patterns: list[str] | None) -> bool:
    if not patterns:
        return True
    lowered = value.lower()
    return any(
        fnmatch.fnmatch(lowered, variant)
        for pattern in patterns
        for variant in _glob_variants(pattern)
    )


def _preset_specs(preset: str) -> list[dict[str, Any]]:
    if preset == "stub_disposition":
        pending = [{"key": "stub_resolution_state", "op": "eq", "value": "pending"}]
        return [
            {"label": "pending_by_name_last_segment", "entity_types": ["EXTERNAL_SYMBOL"], "metadata_filters": pending, "group_by": "name_last_segment", "top_n": 30},
            {"label": "pending_by_dir", "entity_types": ["EXTERNAL_SYMBOL"], "metadata_filters": pending, "group_by": "dir", "top_n": 15},
            {"label": "pending_by_resolution_state", "entity_types": ["EXTERNAL_SYMBOL"], "group_by": "metadata:stub_resolution_state", "top_n": 10},
            {"label": "first_party_collision_check", "entity_types": ["EXTERNAL_SYMBOL"], "metadata_filters": pending, "name_globs": None, "group_by": "name", "top_n": 30},
        ]
    if preset == "domain_coverage":
        missing = [{"key": "bsg.domain", "op": "missing"}]
        return [
            {"label": "missing_domain_by_top_dir", "metadata_filters": missing, "group_by": "dir", "top_n": 30},
            {"label": "missing_domain_by_parent_dir", "metadata_filters": missing, "group_by": "parent_dir", "top_n": 30},
            {"label": "missing_domain_by_type", "metadata_filters": missing, "group_by": "type", "top_n": 15},
        ]
    if preset == "category_coverage":
        missing = [{"key": "bsg.category", "op": "missing"}]
        return [
            {"label": "missing_category_by_dir", "metadata_filters": missing, "group_by": "dir", "top_n": 30},
            {"label": "missing_category_by_type", "metadata_filters": missing, "group_by": "type", "top_n": 15},
        ]
    if preset == "noise_paths":
        try:
            from batho.modules.enrich.gap_report import noise_sets

            markers, suffixes = noise_sets()
        except Exception:
            markers, suffixes = (), ()
        patterns = [f"*{m}*" if m.endswith("/") else f"*{m}" for m in markers]
        patterns += [f"*{s}" for s in suffixes]
        return [
            {"label": "noise_unquarantined_by_dir", "file_patterns": patterns, "group_by": "dir", "top_n": 15},
            {"label": "noise_unquarantined_by_type", "file_patterns": patterns, "group_by": "type", "top_n": 10},
        ]
    raise ValueError(f"Unknown preset '{preset}'.")


def _key_sort_key(key: str) -> tuple[int, str]:
    return (0, key) if key.startswith("bsg.") else (1, key)


def _json_identity(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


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


def _group_sample(
    record: dict[str, Any],
    sample_metadata_keys: list[str] | None = None,
) -> dict[str, Any]:
    sample = {
        "entity_id": record["entity_id"],
        "name": record["name"],
        "entity_type": record["entity_type"],
        "file": record["file"],
        "start_line": record["start_line"],
        "end_line": record["end_line"],
    }
    if sample_metadata_keys is not None:
        sample["metadata"] = {
            key: record["metadata"][key]
            for key in sample_metadata_keys
            if key in record["metadata"]
        }
    return sample


def _build_section(
    group_key: str,
    records: list[dict[str, Any]],
    *,
    samples: int,
    limit: int,
    offset: int,
    filters_applied: dict[str, Any] | None = None,
    include_pagination: bool = True,
    sample_metadata_keys: list[str] | None = None,
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    sample_buckets: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        value = _group_value(group_key, record)
        counts[value] = counts.get(value, 0) + 1
        if samples > 0:
            bucket = sample_buckets.setdefault(value, [])
            if len(bucket) < samples:
                bucket.append(_group_sample(record, sample_metadata_keys))
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    distinct_groups = len(ordered)
    page = ordered[offset : offset + limit]
    pagination = pagination_block(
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
    limits_obj = coerce_limits(ctx.limits)

    @app.tool(
        title="Batho Metadata",
        output_schema=tool_output_schema(SCHEMA),
        meta=tool_meta("refinement", True),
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
        preset: str | None = None,
        entity_types: list[str] | None = None,
        file_patterns: list[str] | None = None,
        name_globs: list[str] | None = None,
        top_n: int | None = None,
        sample_metadata_keys: list[str] | None = None,
    ) -> ToolResult:
        """Explore persisted entity metadata: key catalog, coverage, groups, and samples.

        Use this merged read-only tool to discover which metadata keys exist
        and how complete they are before browsing or refining. Returns a
        deterministic key catalog (counts, coverage, value types, distinct and
        top values, optional samples), filtered by shared metadata predicates
        and optionally grouped by profile-style entity keys. Presets:
        stub_disposition, domain_coverage, noise_paths, category_coverage.
        DO NOT use for raw table reads (batho_table), single-entity lookup
        (batho_entity), or graph traversal (batho_query).
        """
        if (
            isinstance(samples, bool)
            or not isinstance(samples, int)
            or samples < 0
            or samples > MAX_SAMPLES
        ):
            return err(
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
            return err(
                "key_top_values must be an integer between 0 and 20.",
                error_type=CLIENT_ERROR,
                hint="Use key_top_values=10 (default) or 0 to omit top values.",
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return err(
                "limit must be an integer between 1 and 1000.",
                error_type=CLIENT_ERROR,
                hint="Use limit=100 (default, max 1000).",
            )
        limit = min(limit, MAX_LIMIT)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return err(
                "offset must be a non-negative integer.",
                error_type=CLIENT_ERROR,
                hint="Use offset=0 for the first page.",
            )
        if top_n is not None:
            if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
                return err(
                    "top_n must be a positive integer.",
                    error_type=CLIENT_ERROR,
                    hint="Use top_n=30 or omit it.",
                )
            limit = min(top_n, MAX_LIMIT)
        if preset is not None:
            if preset not in (
                "stub_disposition",
                "domain_coverage",
                "noise_paths",
                "category_coverage",
            ):
                return err(
                    f"Unknown preset '{preset}'.",
                    error_type=CLIENT_ERROR,
                    hint="Allowed presets: stub_disposition, domain_coverage, noise_paths, category_coverage.",
                )
            if (
                any(
                    p is not None
                    for p in (entity_types, file_patterns, name_globs, metadata_filters)
                )
                or group_by is not None
                or keys is not None
            ):
                return err(
                    "preset is mutually exclusive with entity_types/file_patterns/name_globs/metadata_filters/group_by/keys.",
                    error_type=CLIENT_ERROR,
                    hint="Pass either a preset OR raw filter parameters — not both.",
                )
        try:
            sample_metadata_keys = validate_metadata_keys(sample_metadata_keys)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="sample_metadata_keys must be a list of strings.",
            )

        try:
            keys = validate_metadata_keys(keys)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="keys must be a list of non-empty metadata key strings.",
            )
        if keys is not None and len(keys) > limits_obj.max_filter_list:
            return err(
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
                    return err(
                        "group_by list must contain 1-6 keys.",
                        error_type=CLIENT_ERROR,
                        hint=f"Allowed keys: {list(valid_groups)} or 'metadata:<key>'.",
                    )
                bad = [key for key in group_by if _bad_group_key(key)]
                if bad:
                    return err(
                        f"Unknown group_by keys: {bad}.",
                        error_type=CLIENT_ERROR,
                        hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                    )
                group_keys = list(group_by)
            elif isinstance(group_by, str):
                if _bad_group_key(group_by):
                    return err(
                        f"Unknown group_by '{group_by}'.",
                        error_type=CLIENT_ERROR,
                        hint=f"Allowed: {list(valid_groups)} or 'metadata:<key>'.",
                    )
                group_keys = [group_by]
            else:
                return err(
                    "group_by must be a string or a list of 1-6 strings.",
                    error_type=CLIENT_ERROR,
                    hint=f"Allowed keys: {list(valid_groups)} or 'metadata:<key>'.",
                )

        try:
            metadata_filters = validate_metadata_filters(
                metadata_filters, max_filters=limits_obj.max_filter_list
            )
        except (ValueError, MetadataFilterError) as exc:
            return err(
                f"Invalid metadata filter: {exc}.",
                error_type=CLIENT_ERROR,
                hint="Each filter needs {key, op, value} with op in "
                "['contains', 'contains_all', 'contains_any', 'eq', 'exists', "
                "'in', 'missing', 'neq', 'not_in'] (value required except for exists/missing).",
            )

        try:
            repo_name, reader, resolved_via = resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )
        entry = registry.get(repo_name) if registry else None
        artifact_err = artifact_preflight_error(repo_name, entry)
        if artifact_err is not None:
            return artifact_err

        table = reader.read_table("agent_views")
        if table.num_rows == 0:
            return err(
                "No entities found in the artifact.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build --root <path>' first.",
            )
        rows_total = int(table.num_rows)
        try:
            artifact_generation = int(manifest_gen(reader))
        except (TypeError, ValueError):
            artifact_generation = 0

        root_path = (
            str(Path(entry.path).resolve()) if entry else str(Path(repo_name).resolve())
        )
        file_by_id = file_paths_by_id(reader, root_path)
        quarantined_ids = (
            set() if include_quarantined else quarantined_entity_ids(table)
        )

        wanted_keys = set(keys) if keys is not None else None
        entity_type_filter = (
            {str(t).upper() for t in entity_types} if entity_types else None
        )
        records: list[dict[str, Any]] = []
        for row in table.to_pylist():
            entity_id = str(row.get("entity_id") or "")
            if entity_id in quarantined_ids:
                continue
            entity_type = str(row.get("entity_type") or "(unknown)")
            if entity_type_filter and entity_type.upper() not in entity_type_filter:
                continue
            name = str(row.get("name") or "")
            if not _matches_globs(name, name_globs):
                continue
            file_id = row.get("file_id", -1)
            try:
                file_path = file_by_id.get(int(file_id))
            except (TypeError, ValueError):
                file_path = None
            if not _matches_globs(file_path or "", file_patterns):
                continue
            metadata = parse_metadata(row.get("metadata_json"))
            if not metadata_matches(metadata, metadata_filters):
                continue
            records.append(
                {
                    "entity_id": entity_id,
                    "name": name,
                    "entity_type": entity_type,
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

        if preset is not None:
            preset_sections: list[dict[str, Any]] = []
            first_party_globs: list[str] | None = None
            first_party_segs: list[str] = []
            if preset == "stub_disposition":
                from batho.modules.enrich.gap_report import (
                    first_party_segments_from_files,
                )

                # Derive from the COMPLETE file inventory (file_tracking)
                # rather than the filtered records — quarantined/generated
                # dirs still define the repo's namespace layout, and
                # under-derivation is the dangerous direction (first-party
                # stubs invisible in the collision table).
                segs = first_party_segments_from_files(file_by_id.values())
                first_party_segs = sorted(segs)
                # Receiver/relative shapes are internal by construction in
                # every repo — never derivable from the file layout.
                first_party_globs = sorted(
                    {f"{seg}.*" for seg in segs}
                    | {"self.*", "this.*", "super.*", ".*", "..*"}
                )
            for spec in _preset_specs(preset):
                if spec.get("name_globs") is None and spec["label"] == "first_party_collision_check":
                    spec = {**spec, "name_globs": first_party_globs or []}
                spec_types = spec.get("entity_types")
                spec_type_filter = (
                    {str(t).upper() for t in spec_types} if spec_types else None
                )
                spec_records = [
                    rec
                    for rec in records
                    if (
                        not spec_type_filter
                        or rec["entity_type"].upper() in spec_type_filter
                    )
                    and _matches_globs(rec["name"], spec.get("name_globs"))
                    and _matches_globs(rec["file"] or "", spec.get("file_patterns"))
                    and metadata_matches(
                        rec["metadata"], spec.get("metadata_filters") or []
                    )
                ]
                section = _build_section(
                    spec["group_by"],
                    spec_records,
                    samples=samples,
                    limit=int(spec.get("top_n", limit)),
                    offset=offset,
                    sample_metadata_keys=sample_metadata_keys,
                )
                section["label"] = spec["label"]
                if spec["label"] == "first_party_collision_check":
                    section["first_party_segments"] = first_party_segs
                preset_sections.append(section)
            structured = {
                "artifact_generation": artifact_generation,
                "rows_total": rows_total,
                "rows_scanned": rows_scanned,
                "sections": preset_sections,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "artifact_generation": artifact_generation,
                    "preset": preset,
                },
            }
            return ToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=_markdown_summary(structured),
                    )
                ],
                structured_content=structured,
                meta=result_meta(structured),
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
                stats["types"].add(value_type_of(value))
                identity = _json_identity(value)
                stats["top"][identity] = stats["top"].get(identity, 0) + 1
                stats["representative"].setdefault(identity, value)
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
            coverage_pct = round(count / rows_scanned * 100, 1) if rows_scanned else 0.0
            distinct_count = len(stats["top"])
            entry_out: dict[str, Any] = {
                "key": key,
                "value_type": resolve_value_type(stats["types"]),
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
            "entity_types": entity_types,
            "file_patterns": file_patterns,
            "name_globs": name_globs,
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

        catalog_total = len(all_catalog_entries)
        catalog_page = all_catalog_entries[offset : offset + limit]
        catalog_pagination = pagination_block(
            limit=limit,
            offset=offset,
            total=catalog_total,
            returned=len(catalog_page),
        )
        if group_keys is None:
            structured["key_catalog"] = catalog_page
            meta["pagination"] = catalog_pagination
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
                sample_metadata_keys=sample_metadata_keys,
            )
            pagination = pagination_block(
                limit=limit,
                offset=offset,
                total=section["distinct_groups"],
                returned=len(section["groups"]),
            )
            structured["key_catalog"] = catalog_page
            structured["group_by"] = group_key
            structured["total_matched"] = section["total_matched"]
            structured["groups"] = section["groups"]
            structured["distinct_groups"] = section["distinct_groups"]
            structured["truncated"] = section["truncated"]
            meta["group_by"] = group_key
            meta["pagination"] = pagination
            meta["catalog_pagination"] = catalog_pagination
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
                    sample_metadata_keys=sample_metadata_keys,
                )
                sections.append(section)
                meta_sections.append(
                    {
                        "group_by": group_key,
                        "pagination": section["pagination"],
                    }
                )
            structured["key_catalog"] = catalog_page
            structured["sections"] = sections
            meta["group_by"] = group_keys
            meta["catalog_pagination"] = catalog_pagination
            meta["sections"] = meta_sections

        structured["meta"] = meta
        result = ToolResult(
            content=[TextContent(type="text", text=_markdown_summary(structured))],
            structured_content=structured,
            meta=result_meta(structured),
        )
        return result
