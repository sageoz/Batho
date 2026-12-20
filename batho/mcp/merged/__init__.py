"""batho/mcp/merged/__init__.py — dynamic discovery for merged read-only MCP tool modules.

Each ``batho/mcp/merged/<name>.py`` module owns one isolated merged tool registration and
exposes ``TOOL_NAMES: tuple[str, ...]`` plus ``register(app, ctx) -> None``. Modules are
discovered deterministically with ``pkgutil.iter_modules``; missing/private/broken modules
are skipped with a debug log so merged tasks can land incrementally.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from batho.mcp._support import McpAppContext
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from batho.core.config.models import McpLimitsConfig
    from batho.mcp.registry import RepoRegistry
    from batho.mcp.sessions import SessionBindingStore

LOGGER = get_logger(__name__, component="mcp.merged")


@dataclass(frozen=True, slots=True)
class MergedToolContext:
    """Shared registration context passed to every merged module's ``register``."""

    registry: RepoRegistry | None = None
    default_root: str | None = None
    session_service: Any = None
    session_bindings: SessionBindingStore | None = None
    config: Any = None
    limits: McpLimitsConfig | None = None
    profile: str = "default"
    allowed_names: frozenset[str] = field(default_factory=frozenset)
    app: FastMCP | None = None
    _tool_names_getter: Callable[[], Iterable[str]] | None = field(
        default=None, repr=False, compare=False
    )
    app_context: McpAppContext | None = field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if self.app_context is None:
            context = McpAppContext(
                registry=self.registry,
                default_root=self.default_root,
                session_service=self.session_service,
                session_bindings=self.session_bindings,
                sessions_config=self.config,
                limits=self.limits,
                profile=self.profile,
            )
            object.__setattr__(self, "app_context", context)

    def resolve_repo(self, repo: str | None) -> tuple[str, Any, str]:
        """Resolve repo to (repo_name, reader, resolved_via) via app context."""
        context = self.app_context
        if context is None:
            raise RuntimeError("MergedToolContext has no application context")
        return context.resolve_repo(repo)

    def effective_tool_names(self) -> tuple[str, ...]:
        """Sorted tool names currently registered on the app (for capabilities)."""
        if self._tool_names_getter is None:
            return ()
        try:
            return tuple(sorted(self._tool_names_getter()))
        except Exception as exc:
            LOGGER.debug(
                "merged_effective_tool_names_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return ()

    @property
    def tool_names(self) -> tuple[str, ...]:
        """Property alias for :meth:`effective_tool_names`."""
        return self.effective_tool_names()

    def is_allowed(self, tool_name: str) -> bool:
        """Return True when ``tool_name`` is permitted by the active profile."""
        return tool_name in self.allowed_names


def _discover_merged_modules() -> list[
    tuple[str, Any, tuple[str, ...], Callable[..., Any]]
]:
    """Import valid merged modules in sorted name order; skip broken ones."""
    discovered: list[tuple[str, Any, tuple[str, ...], Callable[..., Any]]] = []
    try:
        infos = sorted(pkgutil.iter_modules(__path__), key=lambda info: info.name)
    except Exception as exc:
        LOGGER.debug(
            "merged_discovery_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return discovered
    for info in infos:
        name = getattr(info, "name", "")
        if not isinstance(name, str) or not name or name.startswith("_"):
            continue
        module_name = f"{__name__}.{name}"
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:
            LOGGER.debug(
                "merged_module_import_failed",
                module=module_name,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            continue
        tool_names = getattr(module, "TOOL_NAMES", None)
        register = getattr(module, "register", None)
        if (
            isinstance(tool_names, str)
            or not isinstance(tool_names, (tuple, list))
            or not all(isinstance(item, str) for item in tool_names)
        ):
            LOGGER.debug(
                "merged_module_invalid_contract",
                module=module_name,
                field="TOOL_NAMES",
            )
            continue
        if not callable(register):
            LOGGER.debug(
                "merged_module_invalid_contract",
                module=module_name,
                field="register",
            )
            continue
        discovered.append((module_name, module, tuple(tool_names), register))
    return discovered


def register_merged_tools(
    app: FastMCP,
    ctx: MergedToolContext,
) -> tuple[str, ...]:
    """Register discovered merged modules allowed by ``ctx.allowed_names``.

    Returns the sorted tuple of module-declared tool names that were eligible
    and whose module registration completed without raising.
    """
    if not ctx.allowed_names:
        return ()
    registered: list[str] = []
    allowed = set(ctx.allowed_names)
    for module_name, _module, tool_names, register in _discover_merged_modules():
        module_allowed = [name for name in tool_names if name in allowed]
        if not module_allowed:
            LOGGER.debug(
                "merged_module_skipped",
                module=module_name,
                reason="not_in_profile",
            )
            continue
        try:
            register(app, ctx)
        except Exception as exc:
            LOGGER.debug(
                "merged_module_register_failed",
                module=module_name,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            continue
        registered.extend(module_allowed)
    return tuple(sorted(set(registered)))
