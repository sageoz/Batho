"""
batho/context/bsg_map/relativizer.py — Path relativization with caching.
"""

from __future__ import annotations

from pathlib import Path

_OUT_OF_ROOT_PREFIX = "<external>/"


class PathRelativizer:
    """Cached path relativization helper.

    Computes root_path.resolve() once at initialization and maintains
    a persistent cache across calls. Eliminates redundant syscalls when
    relativizing many paths during BSG build/patch operations.

    Relative inputs are resolved against the explicit root (never the
    process cwd); paths resolving outside the root never leak absolute
    machine paths — they are mapped to ``<external>/<name>``.
    """

    def __init__(self, root: str | None = None) -> None:
        if root:
            self._root_path = Path(root).resolve()
        else:
            self._root_path = Path.cwd().resolve()
        self._cache: dict[str, str] = {}

    def __call__(self, p: str) -> str:
        """Convert path *p* (absolute or root-relative) to a root-relative path."""
        cached = self._cache.get(p)
        if cached is not None:
            return cached
        raw = Path(p)
        candidate = raw if raw.is_absolute() else self._root_path / raw
        try:
            # We use resolve() to ensure we're comparing canonical paths
            rel = candidate.resolve().relative_to(self._root_path).as_posix()
        except ValueError:
            # Outside the root: emit a stable, machine-independent marker.
            name = raw.name or candidate.name
            rel = f"{_OUT_OF_ROOT_PREFIX}{name}"
        self._cache[p] = rel
        return rel

    def root_path(self) -> Path:
        """Return the resolved root path."""
        return self._root_path
