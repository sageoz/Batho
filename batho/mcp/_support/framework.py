"""batho/mcp/_support/framework.py — isolated FastMCP component adapter."""

from __future__ import annotations

from typing import Any

from batho.mcp.errors import SERVER_ERROR, err
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.support.framework")


def enumerate_app_components(app: Any) -> tuple[Any, ...]:
    """Enumerate FastMCP components through one strict adapter."""
    try:
        provider = app.local_provider
        components = provider._components
        if not isinstance(components, dict):
            raise AttributeError("local_provider._components is not a dict")
        return tuple(components.values())
    except Exception as exc:
        LOGGER.warning(
            "mcp_component_enumeration_failed",
            error_type=type(exc).__name__,
        )
        raise RuntimeError(
            "Unable to enumerate FastMCP application components."
        ) from exc


def try_enumerate_app_components(app: Any) -> tuple[Any, ...] | None:
    """Best-effort component enumeration for capability/status introspection."""
    try:
        return enumerate_app_components(app)
    except RuntimeError as exc:
        LOGGER.warning(
            "mcp_component_enumeration_degraded",
            error_type=(
                type(exc.__cause__).__name__
                if exc.__cause__ is not None
                else type(exc).__name__
            ),
        )
        return None


def app_tool_names(app: Any, tool_type: Any) -> set[str]:
    """Return registered tool names, raising when enumeration fails."""
    names: set[str] = set()
    for component in enumerate_app_components(app):
        if isinstance(component, tool_type):
            name = getattr(component, "name", None)
            if isinstance(name, str):
                names.add(name)
    return names


def remove_app_tool(app: Any, tool_name: str) -> bool:
    """Remove a registered tool via FastMCP's provider API."""
    try:
        app.local_provider.remove_tool(tool_name)
        LOGGER.info("mcp_tool_disabled", tool=tool_name)
        return True
    except Exception as exc:
        LOGGER.debug(
            "mcp_tool_remove_failed",
            tool=tool_name,
            error_type=type(exc).__name__,
        )
        return False


def remove_app_prompt(app: Any, prompt_name: str) -> bool:
    """Remove a registered prompt via FastMCP's provider API."""
    try:
        app.local_provider.remove_prompt(prompt_name)
        LOGGER.info("mcp_prompt_disabled", prompt=prompt_name)
        return True
    except Exception as exc:
        LOGGER.debug(
            "mcp_prompt_remove_failed",
            prompt=prompt_name,
            error_type=type(exc).__name__,
        )
        return False


def enumeration_failure_result() -> Any:
    return err(
        "Unable to enumerate registered MCP tools; refusing to expose an "
        "unverified tool surface.",
        error_type=SERVER_ERROR,
        hint="Restart the MCP server or check the installed FastMCP version.",
    )
