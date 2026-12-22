"""batho/mcp/profiles.py — MCP server tool profiles and resolution helpers (MP-1)."""

from __future__ import annotations

from typing import Any

ProfileName = str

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
    "batho_repos",
    "batho_maintenance",
)

PROFILE_NAMES: tuple[str, ...] = ("harness",)

_HARNESS_CORE_TOOLS: frozenset[str] = frozenset(
    {
        "batho_path",
        "batho_status",
        "batho_table",
        "batho_refine_trial",
        "batho_refine_apply",
        *SESSION_TOOL_NAMES,
    }
)

PROFILE_TOOLS: dict[str, frozenset[str]] = {
    "harness": frozenset(MERGED_TOOL_NAMES) | _HARNESS_CORE_TOOLS,
}

ALL_TOOL_NAMES: tuple[str, ...] = tuple(sorted(PROFILE_TOOLS["harness"]))

MUTATING_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "batho_maintenance",
        "batho_refine_apply",
        "batho_refine_trial",
        "batho_repos",
        "batho_session",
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
    """Resolve effective profile: explicit > CLI > config > ``harness`` fallback."""
    candidate = explicit if explicit is not None else profile
    if candidate is None:
        candidate = cli_profile
    if candidate is None:
        candidate = config_profile
    if candidate is None and config is not None:
        candidate = config.get("profile") if isinstance(config, dict) else config
    if candidate is None:
        candidate = "harness"
    normalized = str(candidate).strip()
    if normalized not in PROFILE_TOOLS:
        valid = ", ".join(PROFILE_NAMES)
        raise UnknownProfileError(
            f"Unknown MCP tool profile '{normalized}'. Valid profile: {valid}."
        )
    return normalized


def tools_for_profile(profile: str) -> frozenset[str]:
    """Return the frozen tool-name set declared for ``profile``."""
    normalized = resolve_profile(profile)
    return PROFILE_TOOLS[normalized]


def profiles_for_tool(tool_name: str) -> tuple[str, ...]:
    """Return profiles containing ``tool_name`` in canonical profile order."""
    return tuple(name for name in PROFILE_NAMES if tool_name in PROFILE_TOOLS[name])
