"""batho/mcp/_support/schemas.py — canonical MCP schema and descriptor helpers."""

from __future__ import annotations

from typing import Any

from batho.core.config.models import McpLimitsConfig

SCHEMA_MARKER_KEY = "x-batho-schema-version"
SCHEMA_MARKER_VERSION = 1

ERROR_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "error": {"const": True},
        "error_type": {"type": "string"},
        "message": {"type": "string"},
        "retryable": {"type": "boolean"},
        "hint": {"type": "string"},
        "details": {"type": "object"},
    },
    "required": ["error", "error_type", "message", "retryable"],
    "additionalProperties": True,
}

PAGINATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "limit": {
            "type": "integer",
            "description": "Maximum items requested for this page.",
        },
        "offset": {
            "type": "integer",
            "description": "Zero-based index of the first returned item.",
        },
        "total": {
            "type": "integer",
            "description": "Total matching items before pagination (batho_table: filtered row count, equal to total_unfiltered).",
        },
        "next_offset": {
            "type": ["integer", "null"],
            "description": "offset + returned_count when more items exist, else null.",
        },
        "truncated": {
            "type": "boolean",
            "description": "True iff next_offset is not null.",
        },
    },
    "required": ["limit", "offset", "total", "next_offset", "truncated"],
    "additionalProperties": True,
}

SCHEMA_SOURCE: dict[str, Any] = {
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

SCHEMA_NODE: dict[str, Any] = {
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
        "source": SCHEMA_SOURCE,
    },
    "additionalProperties": True,
}

SCHEMA_EDGE: dict[str, Any] = {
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

SCHEMA_CITATION: dict[str, Any] = {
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

REPO_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
    },
    "required": ["repo", "resolved_via", "artifact_generation"],
    "additionalProperties": True,
}

NODE_OUTPUT_SCHEMA = SCHEMA_NODE
EDGE_OUTPUT_SCHEMA = SCHEMA_EDGE

_TYPE_SPECIFIC_KEYWORDS: dict[str, frozenset[str]] = {
    "array": frozenset(
        {
            "items",
            "prefixItems",
            "contains",
            "minItems",
            "maxItems",
            "minContains",
            "maxContains",
            "uniqueItems",
            "unevaluatedItems",
        }
    ),
    "object": frozenset(
        {
            "properties",
            "patternProperties",
            "additionalProperties",
            "required",
            "dependentRequired",
            "dependentSchemas",
            "propertyNames",
            "minProperties",
            "maxProperties",
            "unevaluatedProperties",
        }
    ),
    "string": frozenset(
        {
            "minLength",
            "maxLength",
            "pattern",
            "format",
            "contentEncoding",
            "contentMediaType",
        }
    ),
    "integer": frozenset(
        {
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "multipleOf",
        }
    ),
    "number": frozenset(
        {
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "multipleOf",
        }
    ),
}


def _split_type_array(schema: dict[str, Any]) -> None:
    """Replace non-portable ``type: [...]`` arrays with single-type branches."""
    types = schema.get("type")
    if not isinstance(types, list) or not types or not all(isinstance(t, str) for t in types):
        return
    if len(types) == 1:
        schema["type"] = types[0]
        return
    branches: list[dict[str, Any]] = []
    moved: set[str] = set()
    for type_name in types:
        branch: dict[str, Any] = {"type": type_name}
        for keyword in _TYPE_SPECIFIC_KEYWORDS.get(type_name, frozenset()):
            if keyword in schema:
                branch[keyword] = schema[keyword]
                moved.add(keyword)
        branches.append(branch)
    del schema["type"]
    for keyword in moved:
        schema.pop(keyword, None)
    schema["anyOf"] = branches


def mark_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Stamp the Batho schema marker recursively on a JSON Schema object."""
    _split_type_array(schema)
    schema[SCHEMA_MARKER_KEY] = SCHEMA_MARKER_VERSION
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for sub in properties.values():
            if isinstance(sub, dict):
                mark_schema(sub)
    items = schema.get("items")
    if isinstance(items, dict):
        mark_schema(items)
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        mark_schema(additional)
    for keyword in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for sub in branches:
                if isinstance(sub, dict):
                    mark_schema(sub)
    defs = schema.get("$defs")
    if isinstance(defs, dict):
        for sub in defs.values():
            if isinstance(sub, dict):
                mark_schema(sub)
    return schema


def tool_output_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Mark a success output schema and allow the standard error envelope."""
    success = mark_schema(schema)
    error = mark_schema(
        {
            "type": "object",
            "properties": dict(ERROR_OUTPUT_SCHEMA["properties"]),
            "required": list(ERROR_OUTPUT_SCHEMA["required"]),
            "additionalProperties": True,
        }
    )
    return {
        "type": "object",
        SCHEMA_MARKER_KEY: SCHEMA_MARKER_VERSION,
        "anyOf": [success, error],
    }


def pagination_block(
    *, limit: int, offset: int, total: int, returned: int
) -> dict[str, Any]:
    """Build the standard meta.pagination block."""
    next_offset = offset + returned if (offset + returned) < total else None
    return {
        "limit": int(limit),
        "offset": int(offset),
        "total": int(total),
        "next_offset": next_offset,
        "truncated": next_offset is not None,
    }


def tool_meta(toolset: str, read_only: bool) -> dict[str, Any]:
    """Tool `_meta` payload advertised in the descriptor."""
    return {
        "batho.toolset": toolset,
        "batho.read_only": bool(read_only),
        "batho.output_schema": True,
    }


def coerce_limits(limits: McpLimitsConfig | dict[str, Any] | None) -> McpLimitsConfig:
    if isinstance(limits, McpLimitsConfig):
        return limits
    if isinstance(limits, dict):
        return McpLimitsConfig(**limits)
    return McpLimitsConfig()


def result_meta(structured: dict[str, Any]) -> dict[str, Any]:
    """Build the standardized ToolResult.meta payload from structured meta."""
    meta = structured.get("meta")
    if not isinstance(meta, dict):
        meta = {}
    return {
        "repo": meta.get("repo"),
        "resolved_via": meta.get("resolved_via"),
        "artifact_generation": meta.get("artifact_generation"),
    }
