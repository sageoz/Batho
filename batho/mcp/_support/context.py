"""batho/mcp/_support/context.py — per-app MCP application context and reader pool."""

from __future__ import annotations

import threading
import weakref
from pathlib import Path
from typing import Any

from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.mcp.registry import RepoEntry, RepoRegistry
from batho.mcp.sessions import get_active_session_repo
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import (
    PathSecurityError,
    _canonicalize_untrusted_path,
    sanitize_path,
)

LOGGER = get_logger(__name__, component="mcp.support.context")

_ARTIFACT_HINT = "Run 'batho build' first to create the artifact."

_LIVE_POOLS_LOCK = threading.Lock()
_LIVE_POOLS: weakref.WeakSet[ReaderPool] = weakref.WeakSet()
_FALLBACK_CONTEXTS_LOCK = threading.Lock()
_FALLBACK_CONTEXTS: weakref.WeakKeyDictionary[Any, McpAppContext] = (
    weakref.WeakKeyDictionary()
)


def _track_pool(pool: ReaderPool) -> None:
    with _LIVE_POOLS_LOCK:
        _LIVE_POOLS.add(pool)


def invalidate_reader_pool(repo_name: str, root_path: str | None = None) -> None:
    """Invalidate a repo/root reader across all live per-app pools."""
    with _LIVE_POOLS_LOCK:
        pools = list(_LIVE_POOLS)
    for pool in pools:
        pool.invalidate(repo_name, root_path=root_path)


class ReaderPool:
    """Owns one BathoBundleReader per artifact directory for one app context."""

    __slots__ = (
        "_registry",
        "_readers",
        "_root_readers",
        "_by_artifact_dir",
        "_repo_to_dir",
        "_lock",
        "__weakref__",
    )

    def __init__(self, registry: RepoRegistry | None = None) -> None:
        self._registry = registry
        self._readers: dict[str, BathoBundleReader] = {}
        self._root_readers: dict[str, BathoBundleReader] = {}
        self._by_artifact_dir: dict[str, BathoBundleReader] = {}
        self._repo_to_dir: dict[str, str] = {}
        self._lock = threading.RLock()
        _track_pool(self)

    def _artifact_key(self, artifact_dir: Path | str) -> str:
        return str(Path(artifact_dir).resolve())

    def _get_or_create(
        self, artifact_dir: Path | str, key: str
    ) -> BathoBundleReader:
        with self._lock:
            reader = self._by_artifact_dir.get(key)
            if reader is None:
                reader = BathoBundleReader(artifact_dir)
                self._by_artifact_dir[key] = reader
            return reader

    def get_by_repo(self, repo_name: str) -> BathoBundleReader:
        """Get or create a reader for a named repo from the registry."""
        with self._lock:
            if repo_name in self._readers:
                return self._readers[repo_name]
        if not self._registry:
            raise ValueError(
                f"No registry configured. Cannot resolve repo '{repo_name}'."
            )
        entry = self._registry.get(repo_name)
        if not entry:
            available = [e.name for e in self._registry.list_all()]
            raise ValueError(
                f"Repo '{repo_name}' not found in registry. "
                f"Available repos: {available}"
            )
        key = self._artifact_key(entry.artifact_dir)
        reader = self._get_or_create(entry.artifact_dir, key)
        with self._lock:
            self._readers[repo_name] = reader
            self._repo_to_dir[repo_name] = key
        return reader

    def get_by_artifact_dir(
        self, artifact_dir: Path | str
    ) -> BathoBundleReader:
        """Get or create a reader for a concrete artifact directory."""
        key = self._artifact_key(artifact_dir)
        return self._get_or_create(artifact_dir, key)

    def get_by_root(self, root_path: str) -> BathoBundleReader:
        """Get or create a reader for an explicit root path."""
        resolved = str(Path(root_path).resolve())
        with self._lock:
            if resolved in self._root_readers:
                return self._root_readers[resolved]
        artifact_dir = resolve_bundle_dir(resolved)
        key = self._artifact_key(artifact_dir)
        reader = self._get_or_create(artifact_dir, key)
        with self._lock:
            self._root_readers[resolved] = reader
        return reader

    def invalidate(self, repo_name: str, root_path: str | None = None) -> None:
        """Remove readers for a repo/root after artifact mutation or removal."""
        keys_to_drop: set[str] = set()
        with self._lock:
            removed = self._readers.pop(repo_name, None)
            dir_key = self._repo_to_dir.pop(repo_name, None)
            if dir_key is not None:
                keys_to_drop.add(dir_key)
            if self._registry:
                entry = self._registry.get(repo_name)
                if entry:
                    resolved = str(Path(entry.path).resolve())
                    root_reader = self._root_readers.pop(resolved, None)
                    removed = removed or root_reader
                    keys_to_drop.add(self._artifact_key(entry.artifact_dir))
            if root_path:
                resolved = str(Path(root_path).resolve())
                root_reader = self._root_readers.pop(resolved, None)
                removed = removed or root_reader
                try:
                    keys_to_drop.add(
                        self._artifact_key(resolve_bundle_dir(resolved))
                    )
                except Exception as exc:
                    LOGGER.warning(
                        "mcp_reader_invalidation_path_failed",
                        error_type=type(exc).__name__,
                    )
            for key in keys_to_drop:
                cached = self._by_artifact_dir.pop(key, None)
                removed = removed or cached
            if keys_to_drop:
                for name, key in list(self._repo_to_dir.items()):
                    if key in keys_to_drop:
                        reader = self._readers.pop(name, None)
                        self._repo_to_dir.pop(name, None)
                        removed = removed or reader
            if removed is not None:
                stale_roots = [
                    key
                    for key, reader in self._root_readers.items()
                    if reader is removed
                ]
                for key in stale_roots:
                    self._root_readers.pop(key, None)

    def reader_count_for_repo(self, repo_name: str) -> int:
        with self._lock:
            return 1 if repo_name in self._readers else 0

    def cached_reader_count(self) -> int:
        with self._lock:
            return len(self._by_artifact_dir)


class McpAppContext:
    """Owns registry, root resolver, reader pool, and session wiring for one app."""

    __slots__ = (
        "registry",
        "default_root",
        "reader_pool",
        "session_service",
        "session_bindings",
        "sessions_config",
        "limits",
        "profile",
    )

    def __init__(
        self,
        *,
        registry: RepoRegistry | None = None,
        default_root: str | None = None,
        reader_pool: ReaderPool | None = None,
        session_service: Any = None,
        session_bindings: Any = None,
        sessions_config: Any = None,
        limits: Any = None,
        profile: str | None = None,
    ) -> None:
        self.registry = registry
        self.default_root = default_root
        self.reader_pool = reader_pool or ReaderPool(registry=registry)
        self.session_service = session_service
        self.session_bindings = session_bindings
        self.sessions_config = sessions_config
        self.limits = limits
        self.profile = profile

    def resolve_target(self, repo: str | None) -> tuple[str, str]:
        return resolve_repo_target(repo, self.registry, self.default_root)

    def resolve_repo(
        self, repo: str | None
    ) -> tuple[str, BathoBundleReader, str]:
        target, resolved_via = resolve_repo_target(
            repo, self.registry, self.default_root
        )
        if self.registry and self.registry.get(target):
            return (
                target,
                self.reader_pool.get_by_repo(target),
                resolved_via,
            )
        return target, self.reader_pool.get_by_root(target), resolved_via

    def invalidate(self, repo_name: str, root_path: str | None = None) -> None:
        self.reader_pool.invalidate(repo_name, root_path=root_path)


def bind_app_context(app: Any, context: McpAppContext) -> None:
    setattr(app, "_batho_app_context", context)


def app_context_for(app: Any) -> McpAppContext | None:
    context = getattr(app, "_batho_app_context", None)
    return context if isinstance(context, McpAppContext) else None


def _fallback_app_context(ctx: Any) -> McpAppContext:
    existing = getattr(ctx, "app_context", None)
    if isinstance(existing, McpAppContext):
        return existing
    return McpAppContext(
        registry=getattr(ctx, "registry", None),
        default_root=getattr(ctx, "default_root", None),
        reader_pool=getattr(ctx, "reader_pool", None),
        session_service=getattr(ctx, "session_service", None),
        session_bindings=getattr(ctx, "session_bindings", None),
        sessions_config=getattr(ctx, "config", None),
        limits=getattr(ctx, "limits", None),
        profile=getattr(ctx, "profile", None),
    )


def resolve_repo_for_ctx(
    repo: str | None, ctx: Any
) -> tuple[str, BathoBundleReader, str]:
    """Canonical repo resolver shared by every merged tool."""
    if isinstance(ctx, McpAppContext):
        return ctx.resolve_repo(repo)
    context = getattr(ctx, "app_context", None)
    if not isinstance(context, McpAppContext):
        try:
            with _FALLBACK_CONTEXTS_LOCK:
                cached = _FALLBACK_CONTEXTS.get(ctx)
        except TypeError:
            cached = None
        context = cached or _fallback_app_context(ctx)
        try:
            with _FALLBACK_CONTEXTS_LOCK:
                _FALLBACK_CONTEXTS[ctx] = context
        except TypeError:
            pass
        try:
            setattr(ctx, "app_context", context)
        except Exception as exc:
            LOGGER.debug(
                "mcp_context_bind_failed",
                error_type=type(exc).__name__,
            )
    return context.resolve_repo(repo)


def _repo_ladder_error(registry: RepoRegistry | None) -> ValueError:
    lines = ["Repo resolution failed: no registered repo has a Batho artifact."]
    if registry is not None:
        for entry in registry.list_all():
            state = "present" if RepoRegistry.has_artifact(entry) else "MISSING"
            lines.append(f"  - {entry.name} ({entry.path}) — artifact: {state}")
    lines.append(
        'Fix: pass repo="<name>", call set_default_repo("<name>"), '
        "or run `batho build` in a repo root and add_repo it."
    )
    return ValueError("\n".join(lines))


def resolve_repo_target(
    repo: str | None,
    registry: RepoRegistry | None,
    default_root: str | None,
) -> tuple[str, str]:
    """Resolve (repo_name_or_root, resolved_via) via the DR-1 ladder."""
    if repo:
        if registry and registry.get(repo):
            return repo, "explicit"
        raise ValueError(
            f"Repo '{repo}' is not registered in the MCP registry. "
            f"Available: {[e.name for e in registry.list_all()] if registry else 'no registry'}"
        )
    session_target = get_active_session_repo()
    if session_target is not None and registry:
        session_repo, _has_artifact = session_target
        entry = registry.get(session_repo)
        if entry is not None and RepoRegistry.has_artifact(entry):
            return session_repo, "session"
    if registry:
        entry, via = registry.resolve_default()
        if entry is not None:
            return entry.name, via
        if default_root:
            return str(Path(default_root).resolve()), "root_fallback"
        raise _repo_ladder_error(registry)
    if default_root:
        return str(Path(default_root).resolve()), "root_fallback"
    raise ValueError(
        "No repo specified and no registry entries found. "
        "Call list_repos to see registered repos or pass repo parameter."
    )


def resolve_root_path(
    repo: str | None,
    default_root: str | None,
    registry: RepoRegistry | None,
) -> str:
    """Resolve repository filesystem root path securely."""
    try:
        target, _via = resolve_repo_target(repo, registry, default_root)
        if registry:
            entry = registry.get(target)
            if entry:
                return str(sanitize_path(entry.path, allow_absolute=True))
        return str(sanitize_path(target, allow_absolute=True))
    except PathSecurityError as exc:
        raise ValueError(f"Invalid path: {exc}") from exc


def resolve_lifecycle_target(
    repo: str | None,
    default_root: str | None,
    registry: RepoRegistry | None,
) -> tuple[str, str, str]:
    """Resolve (root_path, canonical_repo_name, resolved_via) via shared ladder."""
    target, resolved_via = resolve_repo_target(repo, registry, default_root)
    if registry:
        entry = registry.get(target)
        if entry is not None:
            try:
                root_path = str(sanitize_path(entry.path, allow_absolute=True))
            except PathSecurityError as exc:
                raise ValueError(f"Invalid path: {exc}") from exc
            return root_path, entry.name, resolved_via
    try:
        root_path = str(sanitize_path(target, allow_absolute=True))
    except PathSecurityError as exc:
        raise ValueError(f"Invalid path: {exc}") from exc
    return root_path, target, resolved_via


def check_artifact(root_path: str) -> str | None:
    """Return missing-artifact message for an explicit root path, or None."""
    resolved = Path(root_path).resolve()
    artifact_dir = resolve_bundle_dir(resolved)
    if not artifact_dir.exists():
        return f"No Batho artifact found at {artifact_dir}."
    return None


def check_artifact_for_repo(entry: RepoEntry) -> str | None:
    if not RepoRegistry.has_artifact(entry):
        return (
            f"No Batho artifact found at {entry.artifact_dir} "
            f"for repo '{entry.name}'."
        )
    return None


def artifact_error_for_resolution(
    repo_name: str, entry: RepoEntry | None
) -> Any | None:
    """Legacy preflight: artifact directory exists (no manifest check)."""
    if entry is not None:
        message = check_artifact_for_repo(entry)
    else:
        message = check_artifact(repo_name)
    if message:
        return err(
            message,
            error_type=EXTERNAL_ERROR,
            hint=_ARTIFACT_HINT,
        )
    return None


def artifact_preflight_error(
    repo_name: str, entry: RepoEntry | None
) -> Any | None:
    """Shared merged-tool preflight: artifact and meta.json must exist."""
    if entry is not None:
        message = check_artifact_for_repo(entry)
        if message:
            return err(
                message,
                error_type=EXTERNAL_ERROR,
                hint=_ARTIFACT_HINT,
            )
        root = entry.path
    else:
        root = repo_name
    resolved = Path(root).resolve()
    artifact_dir = resolve_bundle_dir(resolved)
    if not artifact_dir.exists() or not (artifact_dir / "meta.json").exists():
        return err(
            f"No Batho artifact found at {artifact_dir}.",
            error_type=EXTERNAL_ERROR,
            hint=_ARTIFACT_HINT,
        )
    return None


def reader_for_root(root_path: str) -> BathoBundleReader:
    resolved = str(Path(root_path).resolve())
    return BathoBundleReader(resolve_bundle_dir(resolved))


def canonicalize_input_path(value: str, *, allow_absolute: bool = False) -> str:
    return _canonicalize_untrusted_path(value, allow_absolute=allow_absolute)


def canonicalize_file_scope_value(
    value: Any,
) -> tuple[str | None, Any | None]:
    """Validate a file-scope value and return (normalized_path, typed_error)."""
    try:
        norm_fp = canonicalize_input_path(str(value))
        while norm_fp.startswith("./"):
            norm_fp = norm_fp[2:]
    except PathSecurityError as exc:
        return None, err(
            f"Invalid file path: {exc}",
            error_type=CLIENT_ERROR,
            hint=(
                "scope.value must be a repo-relative path with forward "
                "slashes and no '..' components."
            ),
            details={"code": "INVALID_SCOPE"},
        )
    if not norm_fp:
        return None, err(
            "scope.value must be a non-empty repo-relative path.",
            error_type=CLIENT_ERROR,
            hint="Pass a repo-relative tracked path like 'pkg/seed.py'.",
            details={"code": "INVALID_SCOPE"},
        )
    return norm_fp, None
