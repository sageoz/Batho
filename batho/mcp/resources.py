"""Batho MCP Resources — static and dynamic resources for programmatic clients.

Resources provide read-only data that agents can read via URI references.
This complements tools (which perform actions) and prompts (which guide workflows).
"""

from __future__ import annotations

import json
from typing import Any

from fastmcp import FastMCP

from batho.core.schemas import (
    DEPRECATED_ENTITY_TYPES,
    DEPRECATED_RELATIONSHIP_TYPES,
    ENTITY_CATEGORIES,
    EntityCategory,
    EntityType,
    RelationshipType,
)
from batho.mcp.registry import RepoRegistry


def register_resources(
    app: FastMCP,
    registry: RepoRegistry | None = None,
    *,
    session_service: Any = None,
    session_bindings: Any = None,
    sessions_config: Any = None,
    default_root: str | None = None,
    app_context: Any = None,
) -> None:
    """Register all Batho MCP resources on the FastMCP app."""

    @app.resource("batho://schema")
    def schema() -> str:
        """Batho entity types, relation types, entity categories, and response_format values.

        Returns a JSON document describing the schema of Batho's code graph:
        - Entity types: FUNCTION, CLASS, METHOD, MODULE, VARIABLE, etc.
        - Entity categories: code, external, infrastructure, markup, structural
        - Relation types: CALLS, IMPORTS, USES, REFERENCES, DEFINES, INHERITS, etc.
        - Deprecated types: legacy enum values kept for artifact loading but no
          longer emitted (T14/T15 deprecation contract)
        - Response formats: summary, concise, detailed
        """
        schema_data = {
            "entity_types": [e.name for e in EntityType],
            "entity_categories": {
                c.name.lower(): [et.name for et in ENTITY_CATEGORIES[c]]
                for c in EntityCategory
            },
            "relation_types": [r.name for r in RelationshipType],
            "deprecated_entity_types": sorted(t.name for t in DEPRECATED_ENTITY_TYPES),
            "deprecated_relation_types": sorted(DEPRECATED_RELATIONSHIP_TYPES),
            "response_formats": {
                "summary": "~200-500 tokens, high-level overview only",
                "concise": "~50 tokens per entity, minimal detail",
                "detailed": "~150 tokens per entity, full relationships + source",
            },
            "change_kinds": ["added", "removed", "modified", "renamed"],
        }
        return json.dumps(schema_data, indent=2)

    @app.resource("batho://repos")
    def repos() -> str:
        """List all registered Batho repos with their artifact status.

        Returns a JSON array of repos with name, path, has_artifact, and entity_count.
        Similar to batho_repos(action='list') but accessible as a read-only resource.
        Includes the default-repo ladder state (sticky default + which entry
        repo=None resolves to) per SPEC_MCP_DEFAULT_REPO DR-6.
        """
        if not registry:
            return json.dumps({"error": "No registry configured", "repos": []})
        entries = registry.list_all()
        resolved_default, resolved_via = registry.resolve_default()
        repos_list = []
        for entry in entries:
            has_art = RepoRegistry.has_artifact(entry)
            repos_list.append(
                {
                    "name": entry.name,
                    "path": entry.path,
                    "has_artifact": has_art,
                    "default": resolved_default is not None
                    and entry.name == resolved_default.name,
                }
            )
        return json.dumps(
            {
                "repos": repos_list,
                "total": len(repos_list),
                "sticky_default": registry.default_name(),
                "resolved_via": resolved_via,
            },
            indent=2,
        )

    @app.resource("batho://session")
    def session() -> str:
        """Read-only snapshot of the current MCP session (or its status).

        Mirrors batho_session_status(view="current") without per-tool stats
        by default. Returns structured status JSON when sessions are disabled,
        unavailable, or no session is currently bound; never mutates state.
        """
        from batho.mcp.session_tools import build_session_resource_payload

        payload = build_session_resource_payload(
            session_service,
            registry=registry,
            default_root=default_root,
            sessions_config=sessions_config,
            bindings=session_bindings,
            reader_pool=(
                getattr(app_context, "reader_pool", None)
                if app_context is not None
                else None
            ),
        )
        return json.dumps(payload, indent=2, sort_keys=True)
