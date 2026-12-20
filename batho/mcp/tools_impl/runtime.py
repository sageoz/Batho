"""batho/mcp/tools_impl/runtime.py — shared legacy tool runtime context"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from batho.core.config.models import McpLimitsConfig
from batho.mcp._support import McpAppContext
from batho.mcp.registry import RepoRegistry

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.runtime")


@dataclass(frozen=True, slots=True)
class ToolRuntime:
    """Per-app runtime passed to each legacy tool registration module."""

    registry: RepoRegistry | None
    default_root: str | None
    watcher: Any | None
    limits: McpLimitsConfig
    app_context: McpAppContext
    reader_pool: Any
    status_server_state: dict[str, Any]
    inject_banner: Any
