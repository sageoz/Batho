"""batho_plugin/runtime.py — context-local active PluginHost accessor.

The engine's hot paths (detector, extractor prune sites) need the host
without constructor threading: each extraction worker (or the parent process
for graph-phase stages) binds the active host via
:func:`set_active_plugin_host` and reads it through
:func:`get_active_plugin_host`.

The binding is a :class:`contextvars.ContextVar`, mirroring the engine's
``set_active_root`` pattern (§15.7 read-once caching): it is isolated per
thread and per async context, and spawn workers each bind it in their
initializer. An empty host (the ``--no-plugins`` host) reads as absent so
engine call sites take their compiled-in fallbacks.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

_active_host: ContextVar[Any] = ContextVar("batho_plugin_active_host", default=None)


def set_active_plugin_host(host: Any) -> None:
    """Set the context-local active PluginHost (worker init / build main)."""
    _active_host.set(host)


def get_active_plugin_host() -> Any:
    """Return the active PluginHost for the current context.

    An empty host (no registered plugins — the ``--no-plugins`` host) reads
    as absent, so engine call sites take their compiled-in fallbacks rather
    than dispatching against empty pack data.
    """
    host = _active_host.get()
    if host is not None and not getattr(host, "plugin_ids", True):
        return None
    return host
