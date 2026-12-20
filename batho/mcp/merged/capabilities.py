"""batho/mcp/merged/capabilities.py — MT-12 read-only capabilities manifest.

Registers ``batho_capabilities`` behind the merged profiles: one deterministic
manifest of server identity, effective tools, artifact health, vocabularies,
metadata key summaries, and feature flags. Works without an artifact and never
writes to disk.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.prompts import Prompt
from fastmcp.resources import Resource
from fastmcp.tools import Tool, ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho import __version__ as BATHO_VERSION
from batho.core.schemas import (
    DEPRECATED_ENTITY_TYPES,
    DEPRECATED_RELATIONSHIP_TYPES,
    ENTITY_CATEGORIES,
    EntityType,
    RelationshipType,
    SymbolRole,
    metadata_is_quarantined,
)
from batho.mcp.metadata import METADATA_FILTER_OPS, parse_metadata
from batho.mcp.profiles import (
    MERGED_TOOL_NAMES,
    READ_ONLY_TOOL_NAMES,
    profiles_for_tool,
)
from batho.mcp.registry import RepoRegistry
from batho.mcp.status import (
    _read_table,
    _table_rows,
    active_tables,
    artifact_identity,
    metadata_coverage,
    reconcile_counts,
    refinement_status,
)
from batho.mcp.errors import err
from batho.mcp.tools import (
    _resolve_repo_target,
    _tool_meta,
    _tool_output_schema,
)
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from batho.mcp.merged import MergedToolContext

LOGGER = get_logger(__name__, component="mcp.merged.capabilities")

TOOL_NAMES: tuple[str, ...] = ("batho_capabilities",)

HARNESS_PROFILES: frozenset[str] = frozenset({"harness", "harness-apply", "all"})

_RESPONSE_FORMATS: dict[str, str] = {
    "concise": "~50 tokens per entity, minimal detail",
    "detailed": "~150 tokens per entity, full relationships + source",
    "summary": "~200-500 tokens, high-level overview only",
}
_CHANGE_KINDS: tuple[str, ...] = ("added", "modified", "removed", "renamed")

_ENTITY_TYPES: tuple[str, ...] = tuple(sorted(e.name for e in EntityType))
_DEPRECATED_ENTITY_TYPES: tuple[str, ...] = tuple(
    sorted(t.name for t in DEPRECATED_ENTITY_TYPES)
)
_ENTITY_CATEGORIES: dict[str, list[str]] = {
    category.name.lower(): sorted(et.name for et in ENTITY_CATEGORIES[category])
    for category in sorted(ENTITY_CATEGORIES, key=lambda c: c.name.lower())
}
_RELATIONSHIP_TYPES: tuple[str, ...] = tuple(
    sorted(r.name for r in RelationshipType)
)
_DEPRECATED_RELATIONSHIP_TYPES: tuple[str, ...] = tuple(
    sorted(DEPRECATED_RELATIONSHIP_TYPES)
)
_SYMBOL_ROLES: tuple[str, ...] = tuple(sorted(SymbolRole.__members__.keys()))
_METADATA_FILTER_OPS: tuple[str, ...] = tuple(sorted(METADATA_FILTER_OPS))

_TABLE_ENTRY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "table": {"type": "string"},
        "rows": {"type": "integer"},
    },
    "required": ["table", "rows"],
    "additionalProperties": True,
}

_TOOL_ENTRY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "title": {"type": "string"},
        "read_only": {"type": "boolean"},
        "profiles": {"type": "array", "items": {"type": "string"}},
        "output_schema": {"type": "boolean"},
    },
    "required": ["name", "title", "read_only", "profiles", "output_schema"],
    "additionalProperties": True,
}

_METADATA_KEY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "key": {"type": "string"},
        "count": {"type": "integer"},
        "coverage_pct": {"type": "number"},
        "value_type": {
            "type": "string",
            "enum": ["string", "list", "bool", "number", "mixed"],
        },
    },
    "required": ["key", "count", "coverage_pct", "value_type"],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "server": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "version": {"type": "string"},
                "transport": {"type": "string"},
                "profile": {"type": "string"},
                "tool_count": {"type": "integer"},
                "tool_names": {"type": "array", "items": {"type": "string"}},
                "prompts": {"type": "array", "items": {"type": "string"}},
                "resources": {"type": "array", "items": {"type": "string"}},
            },
            "required": [
                "name",
                "version",
                "transport",
                "profile",
                "tool_count",
                "tool_names",
                "prompts",
                "resources",
            ],
            "additionalProperties": True,
        },
        "artifact": {
            "type": "object",
            "properties": {
                "available": {"type": "boolean"},
                "repo": {"type": ["string", "null"]},
                "resolved_via": {"type": ["string", "null"]},
                "generation": {"type": ["integer", "null"]},
                "schema_version": {"type": ["string", "null"]},
                "last_run_uuid": {"type": ["string", "null"]},
                "tables": {"type": "array", "items": _TABLE_ENTRY_SCHEMA},
                "count_reconciliation": {
                    "type": "object",
                    "additionalProperties": True,
                },
            },
            "required": ["available"],
            "additionalProperties": True,
        },
        "vocabulary": {
            "type": "object",
            "properties": {
                "entity_types": {"type": "array", "items": {"type": "string"}},
                "deprecated_entity_types": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "entity_categories": {
                    "type": "object",
                    "additionalProperties": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "relationship_types": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "deprecated_relationship_types": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "symbol_roles": {"type": "array", "items": {"type": "string"}},
                "response_formats": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "change_kinds": {"type": "array", "items": {"type": "string"}},
                "metadata_filter_ops": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": [
                "entity_types",
                "deprecated_entity_types",
                "entity_categories",
                "relationship_types",
                "deprecated_relationship_types",
                "symbol_roles",
                "response_formats",
                "change_kinds",
                "metadata_filter_ops",
            ],
            "additionalProperties": True,
        },
        "metadata_keys": {
            "type": ["array", "null"],
            "items": _METADATA_KEY_SCHEMA,
        },
        "feature_flags": {
            "type": "object",
            "properties": {
                "refinement_loop": {
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean"},
                        "mode": {"type": "string"},
                        "unattended_enabled": {"type": "boolean"},
                    },
                    "required": ["enabled", "mode", "unattended_enabled"],
                    "additionalProperties": True,
                },
                "harness_profile": {"type": "boolean"},
                "streamable_http": {"type": "boolean"},
                "new_tools": {"type": "boolean"},
            },
            "required": [
                "refinement_loop",
                "harness_profile",
                "streamable_http",
                "new_tools",
            ],
            "additionalProperties": True,
        },
        "tools": {"type": "array", "items": _TOOL_ENTRY_SCHEMA},
        "meta": {
            "type": "object",
            "properties": {
                "artifact_generation": {"type": ["integer", "null"]},
                "repo": {"type": ["string", "null"]},
                "resolved_via": {"type": ["string", "null"]},
            },
            "required": ["artifact_generation", "repo", "resolved_via"],
            "additionalProperties": True,
        },
    },
    "required": [
        "server",
        "artifact",
        "vocabulary",
        "metadata_keys",
        "feature_flags",
        "tools",
        "meta",
    ],
    "additionalProperties": True,
}


def _components(app: Any) -> list[Any]:
    if app is None:
        return []
    try:
        provider = getattr(app, "local_provider", None)
        components = getattr(provider, "_components", None)
        if isinstance(components, dict):
            return list(components.values())
    except Exception as exc:
        LOGGER.debug(
            "capabilities_components_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
    return []


def _component_maps(
    app: Any,
) -> tuple[dict[str, Any], list[str], list[str]]:
    tools: dict[str, Any] = {}
    prompts: set[str] = set()
    resources: set[str] = set()
    for component in _components(app):
        try:
            if isinstance(component, Tool):
                name = getattr(component, "name", None)
                if isinstance(name, str) and name:
                    tools[name] = component
            elif isinstance(component, Prompt):
                name = getattr(component, "name", None)
                if isinstance(name, str) and name:
                    prompts.add(name)
            elif isinstance(component, Resource):
                uri = getattr(component, "uri", None)
                if uri is not None:
                    resources.add(str(uri))
        except Exception as exc:
            LOGGER.debug(
                "capabilities_component_skipped",
                error_type=type(exc).__name__,
                error=str(exc),
            )
    return tools, sorted(prompts), sorted(resources)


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


def _resolve_value_type(types_seen: set[str]) -> str:
    if len(types_seen) == 1:
        return next(iter(types_seen))
    return "mixed"


def _safe_manifest(reader: Any) -> dict[str, Any]:
    getter = getattr(reader, "get_manifest", None)
    if getter is None:
        return {}
    try:
        manifest = getter()
    except Exception as exc:
        LOGGER.debug(
            "capabilities_manifest_unreadable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return {}
    return manifest if isinstance(manifest, dict) else {}


def _target_root(repo: str | None, ctx: Any) -> tuple[str | None, str | None, str | None, str | None]:
    registry = getattr(ctx, "registry", None)
    default_root = getattr(ctx, "default_root", None)
    try:
        target, resolved_via = _resolve_repo_target(repo, registry, default_root)
    except Exception as exc:
        LOGGER.debug(
            "capabilities_repo_unresolved",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return None, None, None, default_root
    entry = registry.get(target) if registry is not None else None
    root = entry.path if entry is not None else target
    return target, resolved_via, root, root


def _metadata_key_summary(
    reader: Any,
    coverage: dict[str, Any],
) -> list[dict[str, Any]]:
    entries = coverage.get("keys") if isinstance(coverage, dict) else None
    if not isinstance(entries, list):
        return []
    wanted = {
        str(entry.get("key"))
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("key"), str)
    }
    types_by_key: dict[str, set[str]] = {key: set() for key in wanted}
    table, error = _read_table(reader, "agent_views")
    if table is not None and error is None:
        for row in _table_rows(table):
            meta = parse_metadata(row.get("metadata_json"))
            if metadata_is_quarantined(meta):
                continue
            for key in wanted.intersection(meta):
                types_by_key[key].add(_value_type_of(meta[key]))
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = entry.get("key")
        if not isinstance(key, str):
            continue
        try:
            count = int(entry.get("count", 0))
        except (TypeError, ValueError):
            count = 0
        try:
            coverage_pct = float(entry.get("coverage_pct", 0.0))
        except (TypeError, ValueError):
            coverage_pct = 0.0
        out.append(
            {
                "key": key,
                "count": count,
                "coverage_pct": coverage_pct,
                "value_type": _resolve_value_type(types_by_key.get(key, set())),
            }
        )
    out.sort(key=lambda item: item["key"])
    return out


def _artifact_block(
    reader: Any,
    repo_name: str,
    resolved_via: str,
    root: str | None,
) -> tuple[dict[str, Any], list[dict[str, Any]] | None, int]:
    identity = artifact_identity(reader)
    try:
        generation = int(identity.get("generation", 0))
    except (TypeError, ValueError):
        generation = 0
    manifest = _safe_manifest(reader)
    schema_version = identity.get("artifact_schema_version")
    if schema_version is not None and not isinstance(schema_version, str):
        schema_version = str(schema_version)
    last_run_uuid = manifest.get("last_run_uuid")
    if last_run_uuid is not None and not isinstance(last_run_uuid, str):
        last_run_uuid = str(last_run_uuid)

    tables: list[dict[str, Any]] = []
    for item in active_tables(reader):
        if not isinstance(item, dict):
            continue
        table_name = item.get("table")
        if not isinstance(table_name, str):
            continue
        rows = item.get("rows")
        if not isinstance(rows, int):
            rows = 0
        tables.append({"table": table_name, "rows": rows})
    tables.sort(key=lambda entry: entry["table"])

    coverage = metadata_coverage(reader, root=root)
    metadata_keys: list[dict[str, Any]] | None
    try:
        metadata_keys = _metadata_key_summary(reader, coverage)
    except Exception as exc:
        LOGGER.warning(
            "capabilities_metadata_keys_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        metadata_keys = []

    artifact = {
        "available": True,
        "repo": repo_name,
        "resolved_via": resolved_via,
        "generation": generation,
        "schema_version": schema_version,
        "last_run_uuid": last_run_uuid,
        "tables": tables,
        "count_reconciliation": reconcile_counts(reader),
    }
    return artifact, metadata_keys, generation


def _vocabulary() -> dict[str, Any]:
    return {
        "entity_types": list(_ENTITY_TYPES),
        "deprecated_entity_types": list(_DEPRECATED_ENTITY_TYPES),
        "entity_categories": {
            key: list(values) for key, values in _ENTITY_CATEGORIES.items()
        },
        "relationship_types": list(_RELATIONSHIP_TYPES),
        "deprecated_relationship_types": list(_DEPRECATED_RELATIONSHIP_TYPES),
        "symbol_roles": list(_SYMBOL_ROLES),
        "response_formats": dict(_RESPONSE_FORMATS),
        "change_kinds": list(_CHANGE_KINDS),
        "metadata_filter_ops": list(_METADATA_FILTER_OPS),
    }


def _tool_descriptors(
    names: tuple[str, ...],
    components: dict[str, Any],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name in sorted(set(names)):
        component = components.get(name)
        title = getattr(component, "title", None) if component is not None else None
        if not isinstance(title, str) or not title.strip():
            title = name
        annotations = (
            getattr(component, "annotations", None)
            if component is not None
            else None
        )
        read_only_hint = (
            getattr(annotations, "readOnlyHint", None)
            if annotations is not None
            else None
        )
        if isinstance(read_only_hint, bool):
            read_only = read_only_hint
        else:
            read_only = name in READ_ONLY_TOOL_NAMES
        output_schema = (
            bool(getattr(component, "output_schema", None))
            if component is not None
            else False
        )
        out.append(
            {
                "name": name,
                "title": title,
                "read_only": read_only,
                "profiles": list(profiles_for_tool(name)),
                "output_schema": output_schema,
            }
        )
    return out


def _render_markdown(structured: dict[str, Any]) -> str:
    server = structured["server"]
    artifact = structured["artifact"]
    vocabulary = structured["vocabulary"]
    flags = structured["feature_flags"]
    tools = structured["tools"]

    lines = [
        f"## Batho Capabilities — {server['name']} {server['version']}",
        "",
        f"- Transport: {server['transport']}",
        f"- Profile: {server['profile']}",
        f"- Tools ({server['tool_count']}): {', '.join(server['tool_names']) or '(none)'}",
        f"- Prompts ({len(server['prompts'])}): {', '.join(server['prompts']) or '(none)'}",
        f"- Resources ({len(server['resources'])}): {', '.join(server['resources']) or '(none)'}",
        "",
        "### Artifact",
    ]
    if artifact.get("available"):
        lines.extend(
            [
                (
                    f"- Available: generation {artifact.get('generation')} "
                    f"({artifact.get('schema_version') or 'unknown schema'}) "
                    f"repo={artifact.get('repo')} via={artifact.get('resolved_via')}"
                ),
                f"- Last run: {artifact.get('last_run_uuid') or 'unknown'}",
                (
                    f"- Count reconciliation: "
                    f"{(artifact.get('count_reconciliation') or {}).get('status', 'unknown')}"
                ),
                (
                    f"- Tables: {len(artifact.get('tables') or [])} | "
                    f"Metadata keys: {len(structured.get('metadata_keys') or [])}"
                ),
            ]
        )
    else:
        lines.append("- Unavailable (no resolvable artifact)")

    lines.extend(
        [
            "",
            "### Feature Flags",
            (
                f"- refinement_loop: enabled={flags['refinement_loop']['enabled']} "
                f"mode={flags['refinement_loop']['mode']} "
                f"unattended_enabled={flags['refinement_loop']['unattended_enabled']}"
            ),
            f"- harness_profile: {flags['harness_profile']}",
            f"- streamable_http: {flags['streamable_http']}",
            f"- new_tools: {flags['new_tools']}",
            "",
            "### Vocabulary",
            (
                f"- entity_types ({len(vocabulary['entity_types'])}): "
                f"{', '.join(vocabulary['entity_types'])}"
            ),
            (
                f"- relationship_types ({len(vocabulary['relationship_types'])}): "
                f"{', '.join(vocabulary['relationship_types'])}"
            ),
            (
                f"- response_formats: "
                f"{', '.join(vocabulary['response_formats'])}"
            ),
            f"- change_kinds: {', '.join(vocabulary['change_kinds'])}",
            (
                f"- metadata_filter_ops: "
                f"{', '.join(vocabulary['metadata_filter_ops'])}"
            ),
            "",
            "### Effective Tools",
        ]
    )
    for entry in tools:
        mode = "read-only" if entry["read_only"] else "mutating"
        lines.append(
            f"- {entry['name']} — {entry['title']} ({mode}; "
            f"profiles={', '.join(entry['profiles']) or 'none'}; "
            f"output_schema={entry['output_schema']})"
        )
    return "\n".join(lines)


def register(app: FastMCP, ctx: MergedToolContext) -> None:
    if "batho_capabilities" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Capabilities",
        output_schema=_tool_output_schema(SCHEMA),
        meta=_tool_meta("diagnostics", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            openWorldHint=False,
            idempotentHint=True,
        ),
    )
    def batho_capabilities(repo: str | None = None) -> ToolResult:
        """Return the manifest of server, artifact, vocabulary, and featured tools.

        USE as a deterministic single-call discovery probe for self-description
        and routing: server identity/version/profile, effective registered
        tools, artifact generation/schema/tables/reconciliation, entity and
        relation vocabularies, metadata key summaries, and feature flags.
        Works without an artifact (artifact.available=false) and never writes
        to disk. DO NOT USE for code-structure queries (use batho_overview or
        batho_query) or raw artifact rows (use read_artifact_table).

        Args:
            repo: Optional repo name or root. If omitted, tries the artifact-aware
                repo ladder; resolution failures degrade to artifact.available=false.
        """
        tool_components, prompt_names, resource_names = _component_maps(ctx.app)
        try:
            effective = tuple(sorted(set(ctx.effective_tool_names())))
        except Exception as exc:
            LOGGER.debug(
                "capabilities_effective_tools_unavailable",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            effective = ()
        if not effective:
            effective = tuple(sorted(tool_components))

        profile = str(getattr(ctx, "profile", "default") or "default")
        app_name = getattr(ctx.app, "name", None)
        server_name = app_name if isinstance(app_name, str) and app_name else "batho"
        transport = "stdio"

        repo_name, resolved_via, root, config_root = _target_root(repo, ctx)
        artifact: dict[str, Any] = {"available": False}
        metadata_keys: list[dict[str, Any]] | None = None
        generation: int | None = 0
        meta_repo: str | None = None
        meta_resolved_via: str | None = "none"

        if repo_name is not None and resolved_via is not None and root is not None:
            entry = ctx.registry.get(repo_name) if getattr(ctx, "registry", None) else None
            artifact_dir = (
                Path(entry.artifact_dir)
                if entry is not None
                else resolve_bundle_dir(root)
            )
            artifact_present = (
                RepoRegistry.has_artifact(entry)
                if entry is not None
                else (artifact_dir / "meta.json").exists()
            )
            if artifact_present and (artifact_dir / "meta.json").exists():
                try:
                    reader = BathoBundleReader(artifact_dir)
                    artifact, metadata_keys, generation = _artifact_block(
                        reader, repo_name, resolved_via, root
                    )
                    meta_repo = repo_name
                    meta_resolved_via = resolved_via
                except Exception as exc:
                    LOGGER.warning(
                        "capabilities_artifact_unavailable",
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                    artifact = {"available": False}
                    metadata_keys = None
                    generation = 0
                    meta_repo = None
                    meta_resolved_via = "none"
            else:
                meta_repo = repo_name
                meta_resolved_via = resolved_via

        refinement = refinement_status(config_root)
        feature_flags = {
            "refinement_loop": {
                "enabled": bool(refinement.get("enabled", True)),
                "mode": str(refinement.get("mode") or "shadow"),
                "unattended_enabled": bool(
                    refinement.get("unattended_enabled", False)
                ),
            },
            "harness_profile": profile in HARNESS_PROFILES,
            "streamable_http": transport in ("streamable-http", "streamable_http", "sse"),
            "new_tools": bool(set(effective) & set(MERGED_TOOL_NAMES)),
        }

        tools = _tool_descriptors(effective, tool_components)
        structured: dict[str, Any] = {
            "server": {
                "name": server_name,
                "version": BATHO_VERSION,
                "transport": transport,
                "profile": profile,
                "tool_count": len(effective),
                "tool_names": list(effective),
                "prompts": prompt_names,
                "resources": resource_names,
            },
            "artifact": artifact,
            "vocabulary": _vocabulary(),
            "metadata_keys": metadata_keys,
            "feature_flags": feature_flags,
            "tools": tools,
            "meta": {
                "artifact_generation": generation,
                "repo": meta_repo,
                "resolved_via": meta_resolved_via,
            },
        }
        return ToolResult(
            content=[TextContent(type="text", text=_render_markdown(structured))],
            structured_content=structured,
        )
