"""batho/mcp/tools_impl/schemas.py — output schemas for retrieval and registry tools"""

from __future__ import annotations

from typing import Any

from batho.mcp._support import (
    EDGE_OUTPUT_SCHEMA,
    NODE_OUTPUT_SCHEMA,
    PAGINATION_SCHEMA,
    mark_schema,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.schemas")


_META_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "total_nodes": {"type": "integer"},
        "total_edges": {"type": "integer"},
        "returned_nodes": {"type": "integer"},
        "returned_edges": {"type": "integer"},
        "offset": {"type": "integer"},
        "limit": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "artifact_generation": {"type": "integer"},
        "tokens_used": {"type": "integer"},
        "token_budget": {"type": "integer"},
        "applied_filters": {"type": "object"},
        "staleness_banner": {"type": "string"},
        "resolved_via": {"type": "string"},
        "unresolved_suppressed": {"type": "integer"},
        "quarantined_suppressed": {"type": "integer"},
        "stub_refs_merged": {"type": "integer"},
        "response_truncated": {"type": "boolean"},
        "edges_truncated": {"type": "boolean"},
        "pagination": PAGINATION_SCHEMA,
    },
    "additionalProperties": True,
}


_FILE_DEPENDENCIES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "outgoing": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "relations": {"type": "object"},
                },
                "required": ["file", "relations"],
                "additionalProperties": True,
            },
        },
        "incoming": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "relations": {"type": "object"},
                },
                "required": ["file", "relations"],
                "additionalProperties": True,
            },
        },
    },
    "required": ["outgoing", "incoming"],
    "additionalProperties": True,
}


GRAPH_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "graph": {
                "type": "object",
                "properties": {
                    "nodes": {"type": "array", "items": NODE_OUTPUT_SCHEMA},
                    "edges": {"type": "array", "items": EDGE_OUTPUT_SCHEMA},
                },
                "required": ["nodes", "edges"],
                "additionalProperties": True,
            },
            "meta": _META_OUTPUT_SCHEMA,
        },
        "required": ["graph", "meta"],
        "additionalProperties": True,
    }
)


FILE_GRAPH_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            **GRAPH_OUTPUT_SCHEMA["properties"],
            "file_dependencies": _FILE_DEPENDENCIES_SCHEMA,
        },
        "required": ["graph", "meta"],
        "additionalProperties": True,
    }
)


OVERVIEW_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "overview": {
                "type": "object",
                "properties": {
                    "stats": {"type": "object"},
                    "communities": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["stats", "communities"],
                "additionalProperties": True,
            },
            "meta": {
                "type": "object",
                "properties": {
                    "artifact_generation": {"type": "integer"},
                    "tokens_used": {"type": "integer"},
                    "token_budget": {"type": "integer"},
                    "truncated": {"type": "boolean"},
                    "resolved_via": {"type": "string"},
                    "staleness_banner": {"type": "string"},
                    "response_truncated": {"type": "boolean"},
                    "pagination": PAGINATION_SCHEMA,
                },
                "additionalProperties": True,
            },
        },
        "required": ["overview", "meta"],
        "additionalProperties": True,
    }
)


TRACE_PATH_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "path": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "entity_id": {"type": "string"},
                        "relation_type": {"type": "string"},
                        "name": {"type": "string"},
                        "direction": {"type": "string"},
                        "metadata": {"type": "object"},
                        "metadata_truncated": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["entity_id", "relation_type"],
                    "additionalProperties": True,
                },
            },
            "depth": {"type": "integer"},
            "meta": {
                "type": "object",
                "properties": {
                    "artifact_generation": {"type": "integer"},
                    "edge_priority": {
                        "type": "object",
                        "properties": {
                            "preference": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "path_edge_kinds": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "excluded_edge_kinds": {"type": "object"},
                            "non_traversable_requested": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "additionalProperties": True,
                    },
                    "applied_filters": {"type": "object"},
                    "resolved_via": {"type": "string"},
                    "staleness_banner": {"type": "string"},
                    "response_truncated": {"type": "boolean"},
                    "pagination": PAGINATION_SCHEMA,
                },
                "additionalProperties": True,
            },
        },
        "required": ["path", "depth", "meta"],
        "additionalProperties": True,
    }
)


_FILE_CONNECTIVITY_CELL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "file": {"type": "string"},
        "relations": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer"},
                    "max_confidence": {"type": "number"},
                    "via": {"type": "array", "items": {"type": "string"}},
                },
                "additionalProperties": True,
            },
        },
    },
    "required": ["file", "relations"],
    "additionalProperties": True,
}


FILE_CONNECTIVITY_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "depends_on": {"type": "array", "items": _FILE_CONNECTIVITY_CELL_SCHEMA},
            "depended_on_by": {
                "type": "array",
                "items": _FILE_CONNECTIVITY_CELL_SCHEMA,
            },
            "external": {
                "type": "object",
                "properties": {
                    "stdlib": {"type": "array", "items": {"type": "string"}},
                    "packages": {"type": "array", "items": {"type": "string"}},
                    "unresolved_count": {"type": "integer"},
                },
                "additionalProperties": True,
            },
            "stats": {
                "type": "object",
                "properties": {
                    "outgoing_files": {"type": "integer"},
                    "incoming_files": {"type": "integer"},
                    "unresolved_stubs": {"type": "integer"},
                    "artifact_generation": {"type": "integer"},
                },
                "additionalProperties": True,
            },
            "meta": _META_OUTPUT_SCHEMA,
        },
        "required": [
            "file",
            "depends_on",
            "depended_on_by",
            "external",
            "stats",
            "meta",
        ],
        "additionalProperties": True,
    }
)


SEARCH_ENTITIES_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "results": {"type": "array", "items": {"type": "object"}},
            "meta": {
                "type": "object",
                "properties": {
                    "total_matches": {"type": "integer"},
                    "returned": {"type": "integer"},
                    "artifact_generation": {"type": "integer"},
                    "unresolved_suppressed": {"type": "integer"},
                    "quarantined_suppressed": {"type": "integer"},
                    "applied_filters": {"type": "object"},
                    "pagination": PAGINATION_SCHEMA,
                    "staleness_banner": {"type": "string"},
                    "response_truncated": {"type": "boolean"},
                },
                "required": ["total_matches", "returned"],
                "additionalProperties": True,
            },
        },
        "required": ["results", "meta"],
        "additionalProperties": True,
    }
)


GET_DELTA_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "changes": {"type": "array", "items": {"type": "object"}},
            "delta_stats": {"type": "object"},
            "run_info": {"type": ["object", "null"]},
            "meta": {
                "type": "object",
                "properties": {
                    "resolved_via": {"type": "string"},
                    "pagination": PAGINATION_SCHEMA,
                    "staleness_banner": {"type": "string"},
                    "response_truncated": {"type": "boolean"},
                },
                "additionalProperties": True,
            },
        },
        "required": ["changes", "delta_stats", "run_info"],
        "additionalProperties": True,
    }
)


LIST_REPOS_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "repos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "path": {"type": "string"},
                        "has_artifact": {"type": "boolean"},
                        "entity_count": {"type": "integer"},
                        "watch": {"type": "boolean"},
                        "sync_state": {"type": "string"},
                        "default": {"type": "boolean"},
                    },
                    "required": [
                        "name",
                        "path",
                        "has_artifact",
                        "entity_count",
                        "watch",
                        "default",
                    ],
                    "additionalProperties": True,
                },
            },
            "total": {"type": "integer"},
            "sticky_default": {"type": ["string", "null"]},
            "resolved_via": {"type": "string"},
        },
        "required": ["repos", "total", "sticky_default", "resolved_via"],
        "additionalProperties": True,
    }
)


ADD_REPO_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "path": {"type": "string"},
            "watch": {"type": "boolean"},
            "watch_mode": {"type": "string"},
            "debounce_ms": {"type": "integer"},
            "max_staleness_ms": {"type": ["integer", "null"]},
            "flush_threshold": {"type": ["integer", "null"]},
            "max_file_size_kb": {"type": ["integer", "null"]},
            "entity_count": {"type": "integer"},
            "has_artifact": {"type": "boolean"},
            "sticky_default": {"type": ["string", "null"]},
        },
        "required": ["name", "path", "watch", "has_artifact", "entity_count"],
        "additionalProperties": True,
    }
)


REMOVE_REPO_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "removed": {"type": "boolean"},
            "sticky_default": {"type": ["string", "null"]},
        },
        "required": ["name", "removed", "sticky_default"],
        "additionalProperties": True,
    }
)


SET_DEFAULT_REPO_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "sticky_default": {"type": ["string", "null"]},
            "has_artifact": {"type": "boolean"},
            "resolved_via": {"type": "string"},
            "resolved_repo": {"type": ["string", "null"]},
        },
        "required": [
            "name",
            "sticky_default",
            "has_artifact",
            "resolved_via",
            "resolved_repo",
        ],
        "additionalProperties": True,
    }
)
