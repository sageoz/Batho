"""batho/mcp/profiles.py — MCP server tool profiles and resolution helpers (MP-1)."""

from __future__ import annotations

from typing import Any

ProfileName = str

LEGACY_TOOL_NAMES: tuple[str, ...] = (
    "list_repos",
    "add_repo",
    "remove_repo",
    "set_default_repo",
    "graph_overview",
    "graph_query",
    "get_entity",
    "trace_path",
    "get_file_graph",
    "file_connectivity",
    "search_entities",
    "get_delta",
    "refine_report",
    "get_communities",
    "profile_entities",
    "refine_trial",
    "refine_apply",
    "read_artifact_table",
    "batho_status",
    "batho_list_runs",
    "batho_history",
    "batho_build",
    "batho_patch",
    "batho_export",
    "batho_gc",
    "batho_fix",
    "batho_load",
)

SESSION_TOOL_NAMES: tuple[str, ...] = (
    "batho_session",
    "batho_session_status",
)

MERGED_TOOL_NAMES: tuple[str, ...] = (
    "batho_overview",
    "batho_query",
    "batho_entity",
    "batho_file",
    "batho_impact",
    "batho_context",
    "batho_metadata",
    "batho_changes",
    "batho_communities",
    "batho_refine_plan",
    "batho_verify",
    "batho_capabilities",
    "batho_refine_validate",
)

ALL_TOOL_NAMES: tuple[str, ...] = (
    LEGACY_TOOL_NAMES + SESSION_TOOL_NAMES + MERGED_TOOL_NAMES
)

LEGACY_TOOLS: tuple[str, ...] = LEGACY_TOOL_NAMES
SESSION_TOOLS: tuple[str, ...] = SESSION_TOOL_NAMES

PROFILE_NAMES: tuple[str, ...] = ("default", "harness", "harness-apply", "all")

_HARNESS_CORE_TOOLS: frozenset[str] = frozenset(
    {
        "list_repos",
        "batho_status",
        "read_artifact_table",
        *SESSION_TOOL_NAMES,
    }
)
_HARNESS_APPLY_EXTRA_TOOLS: frozenset[str] = frozenset(
    {"refine_trial", "refine_apply"}
)

PROFILE_TOOLS: dict[str, frozenset[str]] = {
    "default": frozenset(LEGACY_TOOL_NAMES) | frozenset(SESSION_TOOL_NAMES),
    "harness": frozenset(MERGED_TOOL_NAMES) | _HARNESS_CORE_TOOLS,
    "harness-apply": (
        frozenset(MERGED_TOOL_NAMES)
        | _HARNESS_CORE_TOOLS
        | _HARNESS_APPLY_EXTRA_TOOLS
    ),
    "all": frozenset(ALL_TOOL_NAMES),
}

MUTATING_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "add_repo",
        "remove_repo",
        "set_default_repo",
        "refine_trial",
        "refine_apply",
        "batho_session",
        "batho_build",
        "batho_patch",
        "batho_export",
        "batho_gc",
        "batho_fix",
        "batho_load",
    }
)

READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset(
    name for name in ALL_TOOL_NAMES if name not in MUTATING_TOOL_NAMES
)


class UnknownProfileError(ValueError):
    """Raised when an MCP tool profile name is not recognized."""


def resolve_profile(
    profile: str | None = None,
    *,
    explicit: str | None = None,
    cli_profile: str | None = None,
    config_profile: Any = None,
    config: Any = None,
) -> ProfileName:
    """Resolve effective profile: explicit > CLI > config > ``default``."""
    candidate = explicit if explicit is not None else profile
    if candidate is None:
        candidate = cli_profile
    if candidate is None:
        candidate = config_profile
    if candidate is None and config is not None:
        candidate = config.get("profile") if isinstance(config, dict) else config
    if candidate is None:
        candidate = "default"
    normalized = str(candidate).strip()
    if normalized not in PROFILE_TOOLS:
        valid = ", ".join(PROFILE_NAMES)
        raise UnknownProfileError(
            f"Unknown MCP tool profile '{normalized}'. "
            f"Valid profiles: {valid}."
        )
    return normalized


def tools_for_profile(profile: str) -> frozenset[str]:
    """Return the frozen tool-name set declared for ``profile``."""
    normalized = resolve_profile(profile)
    return PROFILE_TOOLS[normalized]


def profiles_for_tool(tool_name: str) -> tuple[str, ...]:
    """Return profiles containing ``tool_name`` in canonical profile order."""
    return tuple(
        name for name in PROFILE_NAMES if tool_name in PROFILE_TOOLS[name]
    )
