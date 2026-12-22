"""batho/mcp/tools_impl/schemas_admin.py — output schemas for refinement, diagnostics and admin tools"""

from __future__ import annotations

from typing import Any

from batho.mcp._support import (
    PAGINATION_SCHEMA,
    mark_schema,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.schemas_admin")


_COMMUNITY_SUMMARY_ROW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "community_id": {"type": "integer"},
        "label": {"type": ["string", "null"]},
        "level": {"type": ["integer", "null"]},
        "parent": {"type": ["string", "null"]},
        "entity_count": {"type": "integer"},
        "file_count": {"type": "integer"},
        "dominant_dirs": {"type": "array", "items": {"type": "string"}},
        "member_digest": {"type": "string"},
    },
    "required": ["community_id", "entity_count", "file_count", "member_digest"],
    "additionalProperties": True,
}


_COMMUNITY_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "total_live": {"type": "integer"},
        "detail": {"type": "string"},
        "section": {"type": "string"},
        "hint": {"type": "string"},
        "staleness_banner": {"type": "string"},
        "response_truncated": {"type": "boolean"},
        "pagination": PAGINATION_SCHEMA,
    },
    "additionalProperties": True,
}


GET_COMMUNITIES_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "communities": {"type": "array", "items": _COMMUNITY_SUMMARY_ROW_SCHEMA},
            "cards": {"type": "array", "items": {"type": "object"}},
            "candidates": {"type": "array", "items": {"type": "object"}},
            "members": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "community_id": {"type": "integer"},
                        "member_count": {"type": "integer"},
                        "member_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["community_id", "member_count", "member_ids"],
                    "additionalProperties": True,
                },
            },
            "total": {"type": "integer"},
            "truncated": {"type": "boolean"},
            "bundle_hash": {"type": ["string", "null"]},
            "config": {"type": "object"},
            "candidate_counts": {"type": "object"},
            "candidates_available": {"type": "boolean"},
            "meta": _COMMUNITY_META_SCHEMA,
        },
        "required": ["meta"],
        "additionalProperties": True,
    }
)


_PROFILE_GROUP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "value": {"type": "string"},
        "count": {"type": "integer"},
        "samples": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "entity_id": {"type": "string"},
                    "name": {"type": "string"},
                    "entity_type": {"type": "string"},
                    "file": {"type": ["string", "null"]},
                    "start_line": {"type": ["integer", "null"]},
                    "end_line": {"type": ["integer", "null"]},
                    "metadata": {"type": "object"},
                    "metadata_truncated": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "additionalProperties": True,
            },
        },
    },
    "required": ["value", "count"],
    "additionalProperties": True,
}


_PROFILE_SECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "group_by": {"type": "string"},
        "label": {"type": "string"},
        "total_matched": {"type": "integer"},
        "groups": {"type": "array", "items": _PROFILE_GROUP_SCHEMA},
        "distinct_groups": {"type": "integer"},
        "truncated": {"type": "boolean"},
        "filters_applied": {"type": "object"},
    },
    "required": ["group_by", "total_matched", "groups", "distinct_groups", "truncated"],
    "additionalProperties": True,
}


PROFILE_ENTITIES_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "total_matched": {"type": "integer"},
            "total_rows": {"type": "integer"},
            "groups": {"type": "array", "items": _PROFILE_GROUP_SCHEMA},
            "distinct_groups": {"type": "integer"},
            "truncated": {"type": "boolean"},
            "sections": {"type": "array", "items": _PROFILE_SECTION_SCHEMA},
            "meta": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "resolved_via": {"type": "string"},
                    "group_by": {"type": ["string", "array"]},
                    "preset": {"type": ["string", "null"]},
                    "filters_applied": {"type": "object"},
                    "samples_requested": {"type": "integer"},
                    "staleness_banner": {"type": "string"},
                    "response_truncated": {"type": "boolean"},
                    "pagination": PAGINATION_SCHEMA,
                },
                "additionalProperties": True,
            },
        },
        "required": ["total_rows", "meta"],
        "additionalProperties": True,
    }
)


_REFINE_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": ["integer", "null"]},
        "latest_run_uuid": {"type": ["string", "null"]},
        "reported_run_uuid": {"type": ["string", "null"]},
        "enrich_artifacts_available": {"type": "boolean"},
        "bundle_hash": {"type": ["string", "null"]},
        "section": {"type": "string"},
        "aborted": {"type": "string"},
        "staleness_banner": {"type": "string"},
        "response_truncated": {"type": "boolean"},
        "pagination": PAGINATION_SCHEMA,
    },
    "additionalProperties": True,
}


REFINE_REPORT_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "sections": {
                "type": "object",
                "properties": {
                    "summary": {"type": "object"},
                    "gaps": {"type": "object"},
                    "fitness": {"type": "object"},
                    "journal": {"type": "object"},
                },
                "additionalProperties": True,
            },
            "meta": _REFINE_META_SCHEMA,
        },
        "required": ["sections", "meta"],
        "additionalProperties": True,
    }
)


REFINE_TRIAL_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "outcome": {"type": ["string", "null"]},
            "attempt_id": {"type": ["string", "null"]},
            "val_bpb_before": {"type": ["number", "null"]},
            "val_bpb_after": {"type": ["number", "null"]},
            "reason": {"type": ["string", "null"]},
            "declared_target": {"type": "string"},
            "deltas": {"type": "object"},
            "gaps_firing": {"type": "array"},
            "mode": {"type": "string"},
            "flipped_files": {"type": "array", "items": {"type": "string"}},
            "meta": _REFINE_META_SCHEMA,
        },
        "required": ["outcome", "meta"],
        "additionalProperties": True,
    }
)


REFINE_APPLY_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "validation": {
                "type": "object",
                "properties": {
                    "validated_files": {"type": "integer"},
                    "passed": {"type": "boolean"},
                    "errors": {"type": "array"},
                    "warnings": {"type": "array"},
                },
                "required": ["validated_files", "passed", "errors", "warnings"],
                "additionalProperties": True,
            },
            "plugins": {"type": "object"},
            "communities": {"type": "object"},
            "bundle_hash": {"type": ["string", "null"]},
            "dry_run": {"type": "boolean"},
            "meta": _REFINE_META_SCHEMA,
        },
        "required": ["validation", "plugins", "communities", "dry_run", "meta"],
        "additionalProperties": True,
    }
)


READ_ARTIFACT_TABLE_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "rows": {"type": "array", "items": {"type": "object"}},
            "total_unfiltered": {
                "type": "integer",
                "description": "Rows matching the predicate (or all rows when where is absent), before limit/offset.",
            },
            "truncated": {"type": "boolean"},
            "columns_returned": {"type": "array", "items": {"type": "string"}},
            "tables": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "table": {"type": "string"},
                        "columns": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "type": {"type": "string"},
                                },
                                "required": ["name", "type"],
                                "additionalProperties": True,
                            },
                        },
                        "row_count": {"type": "integer"},
                        "error": {"type": "string"},
                        "payload_guarded": {"type": "boolean"},
                        "note": {"type": "string"},
                    },
                    "required": ["table"],
                    "additionalProperties": True,
                },
            },
            "meta": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "resolved_via": {"type": "string"},
                    "table": {"type": "string"},
                    "offset": {"type": "integer"},
                    "limit": {"type": "integer"},
                    "describe": {"type": "boolean"},
                    "pagination": PAGINATION_SCHEMA,
                    "staleness_banner": {"type": "string"},
                    "response_truncated": {"type": "boolean"},
                },
                "additionalProperties": True,
            },
        },
        "required": ["meta"],
        "anyOf": [
            {"required": ["rows", "total_unfiltered", "truncated", "columns_returned"]},
            {"required": ["tables"]},
        ],
        "additionalProperties": True,
    }
)


BATHO_STATUS_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "repos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "repo": {"type": "string"},
                        "path": {"type": "string"},
                        "has_artifact": {"type": "boolean"},
                        "default": {"type": "boolean"},
                        "run_count": {"type": "integer"},
                        "latest_run_uuid": {"type": ["string", "null"]},
                        "unindexed_files": {"type": "integer"},
                        "dangling_edges": {
                            "type": ["object", "null"],
                            "properties": {
                                "count": {"type": "integer"},
                                "pct": {"type": "number"},
                            },
                            "additionalProperties": True,
                        },
                        "watching": {"type": "boolean"},
                        "watch_mode": {"type": "string"},
                        "sync_state": {"type": "string"},
                        "pending_sync_files": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "oldest_pending_age_s": {"type": ["integer", "number"]},
                        "last_flush_reason": {"type": ["string", "null"]},
                        "vcs_op_hold": {"type": "boolean"},
                        "last_synced": {"type": ["string", "null"]},
                        "debounce_ms": {"type": "integer"},
                    },
                    "additionalProperties": True,
                },
            },
            "total": {"type": "integer"},
            "sticky_default": {"type": ["string", "null"]},
            "resolved_via": {"type": "string"},
            "artifact_schema_version": {"type": ["string", "null"]},
            "generation": {"type": "integer"},
            "active_tables": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "table": {"type": "string"},
                        "rows": {"type": "integer"},
                        "error": {"type": "string"},
                    },
                    "required": ["table"],
                    "additionalProperties": True,
                },
            },
            "count_reconciliation": {
                "type": "object",
                "properties": {
                    "status": {"type": "string"},
                    "runs_row": {"type": ["object", "null"]},
                    "views": {"type": "object"},
                    "delta": {"type": ["object", "null"]},
                    "note": {"type": "string"},
                },
                "required": ["status", "runs_row", "views", "delta", "note"],
                "additionalProperties": True,
            },
            "metadata_coverage": {
                "type": "object",
                "properties": {
                    "rows_total": {"type": "integer"},
                    "rows_scanned": {"type": "integer"},
                    "keys": {"type": "array", "items": {"type": "object"}},
                    "coverage_pct": {"type": "object"},
                    "gaps": {"type": "object"},
                },
                "required": [
                    "rows_total",
                    "rows_scanned",
                    "keys",
                    "coverage_pct",
                    "gaps",
                ],
                "additionalProperties": True,
            },
            "refinement": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean"},
                    "mode": {"type": "string"},
                    "unattended_enabled": {"type": "boolean"},
                    "journal_head": {"type": "integer"},
                },
                "required": ["enabled", "mode", "unattended_enabled", "journal_head"],
                "additionalProperties": True,
            },
            "server": {
                "type": "object",
                "properties": {
                    "version": {"type": "string"},
                    "tool_count": {"type": "integer"},
                    "transport": {"type": "string"},
                },
                "required": ["version", "tool_count", "transport"],
                "additionalProperties": True,
            },
        },
        "required": ["repos", "total", "sticky_default", "resolved_via"],
        "additionalProperties": True,
    }
)


BATHO_LIST_RUNS_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "repo": {"type": "string"},
            "runs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "run_uuid": {"type": "string"},
                        "run_type": {"type": "string"},
                        "started_at": {"type": ["string", "null"]},
                        "completed_at": {"type": ["string", "null"]},
                        "git_commit": {"type": ["string", "null"]},
                    },
                    "required": ["run_uuid", "run_type"],
                    "additionalProperties": True,
                },
            },
            "total_runs": {"type": "integer"},
            "resolved_via": {"type": "string"},
            "meta": {
                "type": "object",
                "properties": {
                    "pagination": PAGINATION_SCHEMA,
                    "response_truncated": {"type": "boolean"},
                },
                "required": ["pagination"],
                "additionalProperties": True,
            },
        },
        "required": ["repo", "runs", "total_runs", "resolved_via", "meta"],
        "additionalProperties": True,
    }
)


_HISTORY_META_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "resolved_via": {"type": "string"},
        "pagination": PAGINATION_SCHEMA,
        "staleness_banner": {"type": "string"},
        "response_truncated": {"type": "boolean"},
    },
    "required": ["resolved_via"],
    "additionalProperties": True,
}


BATHO_HISTORY_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "run_id": {"type": "string"},
            "entity_id": {"type": "string"},
            "file_path": {"type": "string"},
            "changes": {"type": "array", "items": {"type": "object"}},
            "history": {"type": "array", "items": {"type": "object"}},
            "meta": _HISTORY_META_SCHEMA,
        },
        "required": ["meta"],
        "anyOf": [
            {"required": ["run_id", "changes"]},
            {"required": ["entity_id", "history"]},
            {"required": ["file_path", "changes"]},
        ],
        "additionalProperties": True,
    }
)


BATHO_BUILD_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "repo": {"type": "string"},
            "run_id": {"type": "string"},
            "entity_count": {"type": "integer"},
            "relationship_count": {"type": "integer"},
            "file_count": {"type": "integer"},
            "duration_ms": {"type": ["integer", "number"]},
            "warnings": {"type": "array"},
        },
        "required": ["success"],
        "additionalProperties": True,
    }
)


BATHO_PATCH_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "repo": {"type": "string"},
            "run_id": {"type": "string"},
            "changes_applied": {"type": "integer"},
            "added": {"type": "integer"},
            "modified": {"type": "integer"},
            "deleted": {"type": "integer"},
            "nodes_added": {"type": "integer"},
            "nodes_removed": {"type": "integer"},
            "nodes_modified": {"type": "integer"},
            "nodes_renamed": {"type": "integer"},
            "duration_ms": {"type": ["integer", "number"]},
        },
        "required": ["success", "repo", "run_id"],
        "additionalProperties": True,
    }
)


BATHO_EXPORT_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "output_path": {"type": ["string", "null"]},
            "file_size": {"type": "integer"},
            "tokens": {"type": "integer"},
            "data": {"type": "object"},
            "result": {"type": "object"},
        },
        "required": ["success"],
        "additionalProperties": True,
    }
)


BATHO_GC_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "subcommand": {"type": "string"},
            "result": {"type": "object"},
        },
        "required": ["success", "subcommand", "result"],
        "additionalProperties": True,
    }
)


BATHO_FIX_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "repo": {"type": "string"},
            "issues_found": {"type": "integer"},
            "repaired": {"type": "integer"},
            "repairs_attempted": {"type": "integer"},
            "checks_passed": {"type": "integer"},
            "checks_failed": {"type": "integer"},
            "checks_fixed": {"type": "integer"},
            "checks_skipped": {"type": "integer"},
            "repairs_count": {"type": "integer"},
            "dry_run": {"type": "boolean"},
        },
        "required": ["success", "repo"],
        "additionalProperties": True,
    }
)


BATHO_LOAD_OUTPUT_SCHEMA: dict[str, Any] = mark_schema(
    {
        "type": "object",
        "properties": {
            "success": {"type": "boolean"},
            "repo": {"type": "string"},
            "generation": {"type": "integer"},
            "tables_loaded": {"type": "integer"},
        },
        "required": ["success", "repo", "generation", "tables_loaded"],
        "additionalProperties": True,
    }
)
