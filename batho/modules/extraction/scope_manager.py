from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Set, Iterator

from batho.core.config import get_active_root
from batho.modules.extraction.package_roots import derived_module_variants
from batho.utils.logging import get_logger

logger = get_logger(__name__, component="scope_manager")

# Pre-compiled regex for removing parameter hash suffixes from symbol names
_PARAM_HASH_PATTERN = re.compile(r'_\[[a-fA-F0-9]+\]')

# Languages sharing one stdlib/dep surface — a namespaced lookup for one
# falls back to its sibling before the flat key (npm covers both JS and TS;
# the JVM family compiles jointly — G1).
_LANG_SIBLINGS: dict[str, tuple[str, ...]] = {
    "javascript": ("typescript",),
    "typescript": ("javascript",),
    "java": ("kotlin", "scala"),
    "kotlin": ("java", "scala"),
    "scala": ("java", "kotlin"),
}


def _namespaced_keys(name: str, lang_hint: str) -> List[str]:
    """Namespaced lookup candidates for ``name`` under ``lang_hint``.

    Yields ``"{lang}:{name}"`` then sibling-language variants. The flat
    ``name`` fallback is handled by the caller.
    """
    keys = [f"{lang_hint}:{name}"]
    for sibling in _LANG_SIBLINGS.get(lang_hint, ()):
        keys.append(f"{sibling}:{name}")
    return keys


@dataclass
class SymbolInfo:
    """Information about a symbol in scope."""
    symbol_id: str
    symbol_type: str  # class, function, variable, etc.
    scope_path: str
    is_external: bool = False
    is_heuristic: bool = False


class ReadWriteLock:
    """
    A fair reader-writer lock that prevents starvation.
    Multiple readers can hold the lock simultaneously, but only one writer.
    Uses a FIFO queue to ensure fairness and prevent writer starvation.
    """
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._readers_ok = threading.Condition(self._lock)
        self._writers_ok = threading.Condition(self._lock)
        self._readers = 0
        self._writers = 0
        self._waiting_readers = 0
        self._waiting_writers = 0
        self._write_turn = False  # True if writers have priority

    def acquire_read(self) -> None:
        with self._lock:
            self._waiting_readers += 1
            # Wait if there are active writers or if it's write turn and there are waiting writers
            while self._writers > 0 or (self._write_turn and self._waiting_writers > 0):
                self._readers_ok.wait()
            self._waiting_readers -= 1
            self._readers += 1

    def release_read(self) -> None:
        with self._lock:
            self._readers -= 1
            if self._readers == 0:
                # Give writers a turn if any are waiting
                if self._waiting_writers > 0:
                    self._write_turn = True
                self._writers_ok.notify_all()
                self._readers_ok.notify_all()

    def acquire_write(self) -> None:
        with self._lock:
            self._waiting_writers += 1
            # Wait for all readers to finish and current writer to release
            while self._readers > 0 or self._writers > 0:
                self._writers_ok.wait()
            self._waiting_writers -= 1
            self._writers = 1

    def release_write(self) -> None:
        with self._lock:
            self._writers = 0
            # Give readers a turn if any are waiting
            if self._waiting_readers > 0:
                self._write_turn = False
            self._readers_ok.notify_all()
            self._writers_ok.notify_all()

    @contextmanager
    def read_lock(self) -> Iterator[None]:
        self.acquire_read()
        try:
            yield
        finally:
            self.release_read()

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        self.acquire_write()
        try:
            yield
        finally:
            self.release_write()





class ScopeManager:
    """
    Manages hierarchical scopes for symbol resolution.

    Supports nested scopes (module -> class -> function) and
    cross-file symbol resolution via a global symbol table.
    """

    def __init__(self) -> None:
        self._local_data = threading.local()

        # Partitioned locks and data stores
        self._global_lock = threading.RLock()
        self._locks: Dict[str, ReadWriteLock] = {}

        # Maps partition_key -> (name -> SymbolInfo)
        self._partitioned_global: Dict[str, Dict[str, SymbolInfo]] = {}
        self._partitioned_local: Dict[str, Dict[str, Dict[str, SymbolInfo]]] = {}

        # Sentinel cache for failed lookups (Eclipse JDT TheNotFoundType pattern).
        # Avoids repeated O(n) lookups for names known to be unresolvable.
        # Must be cleared via clear_failed_lookups() after registering new symbols.
        self._failed_lookups: Set[str] = set()
        self._failed_lock = threading.Lock()

        # Lazily-built module-suffix index (T11 package-alias resolution).
        # Populated by the graph builder; every symbol-table mutation must
        # invalidate it via _invalidate_resolution_indexes().
        self._batho_module_suffix_index = None

        # Stdlib flat-key precedence: a third-party flat registration must
        # never overwrite (or pre-empt) a stdlib flat key — e.g. `black`
        # re-exports `Enum`, and without this guard `enum.Enum` resolves to
        # black's copy. Stdlib registrations always win.
        self._stdlib_flat_keys: Set[str] = set()
        self._stdlib_lock = threading.Lock()

    @property
    def _scope_stack(self) -> List[str]:
        if not hasattr(self._local_data, "stack"):
            self._local_data.stack = []
        return self._local_data.stack

    def _get_partition_key(self, name: str) -> str:
        """Partition symbol tables by package/namespace prefix to reduce lock contention."""
        # E.g. hierarchical ID prefix: 'batho pip my_app' -> partition 'my_app'
        if name.startswith("batho "):
            parts = name.split()
            if len(parts) >= 3:
                return parts[2]
        
        # Fallback: first component of dot-path or slash-path
        clean_name = name.replace("/", ".").replace("#", ".").replace("().", "")
        parts = clean_name.split(".")
        return parts[0] if parts else "default"

    def _get_partition_lock(self, partition: str) -> ReadWriteLock:
        with self._global_lock:
            if partition not in self._locks:
                self._locks[partition] = ReadWriteLock()
                self._partitioned_global[partition] = {}
                self._partitioned_local[partition] = {}
            return self._locks[partition]

    def push_scope(self, scope_name: str, scope_type: str) -> str:
        """Enter a new scope and return its full path."""
        # scope_stack is thread-local, no locks needed to manipulate the stack itself
        stack = self._scope_stack
        if stack:
            parent = stack[-1]
            scope_path = f"{parent}/{scope_name}"
        else:
            scope_path = scope_name

        stack.append(scope_path)
        
        # Initialize local scope map for the new path
        partition = self._get_partition_key(scope_path)
        lock = self._get_partition_lock(partition)
        with lock.write_lock():
            self._partitioned_local[partition].setdefault(scope_path, {})
            
        return scope_path

    def pop_scope(self) -> Optional[str]:
        """Exit current scope and return its path."""
        stack = self._scope_stack
        if not stack:
            return None
        return stack.pop()

    def get_current_scope(self) -> str:
        """Get current scope path, or empty string if no scope."""
        stack = self._scope_stack
        return stack[-1] if stack else ""

    def _invalidate_resolution_indexes(self) -> None:
        """Clear lazily-built resolution indexes after a symbol-table
        mutation. Only the module-suffix index today — the failed-lookup
        sentinel cache is NOT cleared here (it would defeat the cache)."""
        self._batho_module_suffix_index = None

    def define_symbol(self, name: str, symbol_id: str, symbol_type: str, is_global: bool = False) -> None:
        """Define a symbol in the current scope or the global table."""
        if symbol_id.startswith("unresolved:"):
            # Contract guard: a contextual stub is a reference-site record,
            # never a resolution target. Registering one lets exact_match
            # resolve stubs to stubs (or to themselves).
            logger.warning(
                "stub_symbol_registration_rejected",
                name=name, symbol_id=symbol_id,
            )
            return
        # Module-suffix index contract: the lazily-built index maps dotted
        # suffixes of FIRST-PARTY MODULE symbols only (build_module_suffix_index
        # filters is_external and symbol_type != "MODULE"). Non-module defines
        # cannot change it — invalidating on every define defeated the cache
        # and forced a full global-table rescan per stub during resolution.
        if symbol_type == "MODULE":
            self._invalidate_resolution_indexes()
        current_scope = self.get_current_scope()
        symbol_info = SymbolInfo(
            symbol_id=symbol_id,
            symbol_type=symbol_type,
            scope_path=current_scope,
            is_external=False
        )

        clean_name = _PARAM_HASH_PATTERN.sub('', name)

        if is_global or not current_scope:
            partition = self._get_partition_key(name)
            lock = self._get_partition_lock(partition)
            with lock.write_lock():
                self._partitioned_global[partition][name] = symbol_info
            if clean_name != name:
                clean_partition = self._get_partition_key(clean_name)
                clean_lock = self._get_partition_lock(clean_partition)
                with clean_lock.write_lock():
                    self._partitioned_global[clean_partition][clean_name] = symbol_info
        else:
            partition = self._get_partition_key(current_scope)
            lock = self._get_partition_lock(partition)
            with lock.write_lock():
                self._partitioned_local[partition].setdefault(current_scope, {})[name] = symbol_info
                if clean_name != name:
                    self._partitioned_local[partition].setdefault(current_scope, {})[clean_name] = symbol_info

    def define_global_symbol_qualified(self, name: str, symbol_id: str, symbol_type: str, filepath: str, is_global: bool = False) -> None:
        """
        Define a symbol in the scope manager under its local name,
        as well as its qualified names relative to the package root.
        """
        # Always define the unqualified name
        self.define_symbol(name, symbol_id, symbol_type, is_global=is_global)
        
        # Calculate qualified names relative to the package root
        if is_global:
            root = get_active_root()
            module_parts = []
            fp = Path(filepath)
            if root:
                try:
                    candidate = fp if fp.is_absolute() else root / fp
                    rel_path = candidate.relative_to(root)
                    module_parts = list(rel_path.with_suffix("").parts)
                except ValueError:
                    pass
            if not module_parts and not fp.is_absolute():
                # filepath is already repo-relative; its parts ARE the module path.
                # Degenerate paths ('', '.') have no name — with_suffix raises
                # "PosixPath('.') has an empty name" for them; external-scope
                # rows ride on the '.' pseudo-file, so this must not crash.
                try:
                    module_parts = list(fp.with_suffix("").parts)
                except ValueError:
                    pass
            if not module_parts:
                stem = fp.stem if fp.name else ""
                if stem and stem != "__init__":
                    module_parts = [stem]
                elif fp.parent.name:
                    module_parts = [fp.parent.name]

            if module_parts and module_parts[-1] == "__init__":
                module_parts.pop()

            module_parts = [p for p in module_parts if p]
            if module_parts:
                variants = [module_parts]
                # Register every evidence-derived import-path spelling too —
                # stub FQNs use import paths, not file paths. Package-marker
                # chains, manifest-declared roots, and configured roots are
                # computed per file; nothing is guessed by directory name.
                for dv in derived_module_variants(root, module_parts):
                    if dv and dv != module_parts:
                        variants.append(dv)
                for parts in variants:
                    module_dot = ".".join(parts)
                    module_slash = "/".join(parts)

                    # Define qualified variants
                    self.define_symbol(f"{module_dot}.{name}", symbol_id, symbol_type, is_global=is_global)
                    self.define_symbol(f"{module_slash}/{name}", symbol_id, symbol_type, is_global=is_global)

    def add_external_symbol(self, name: str, symbol_id: str, symbol_type: str, *, stdlib: bool = False) -> None:
        """Add an external symbol (from another package) to global table.

        ``stdlib=True`` marks the registration as language-stdlib: it always
        lands (overwriting any earlier same-name flat hit) and claims the
        flat key so later third-party registrations of the same bare name
        (common for re-exports) are rejected instead of shadowing the
        stdlib symbol.

        No index invalidation here: externals are excluded from the
        module-suffix index by construction (build_module_suffix_index filters
        ``is_external``), and dotpath synthesis registers synthesized externals
        per resolved stub — invalidating on each would rebuild the index once
        per stub (the module-suffix rebuild storm).
        """
        if not stdlib:
            with self._stdlib_lock:
                if name in self._stdlib_flat_keys:
                    logger.debug(
                        "external_shadow_rejected",
                        name=name, symbol_id=symbol_id,
                    )
                    return
        else:
            with self._stdlib_lock:
                self._stdlib_flat_keys.add(name)
        symbol_info = SymbolInfo(
            symbol_id=symbol_id,
            symbol_type=symbol_type,
            scope_path="external",
            is_external=True
        )

        partition = self._get_partition_key(name)
        lock = self._get_partition_lock(partition)
        
        with lock.write_lock():
            self._partitioned_global[partition][name] = symbol_info

    def iter_global_symbols(self, prefix: str = "") -> Iterator[Tuple[str, SymbolInfo]]:
        """Iterate registered global symbols whose name starts with prefix.

        Used for package re-export aliasing (``from .mod import *`` in
        __init__.py) which must enumerate a submodule's public names.

        Each partition is snapshotted before yielding: callers register
        aliases mid-iteration (``define_symbol`` inside the loop), and a
        live ``dict.items()`` view raises ``RuntimeError`` on mutation.
        """
        with self._global_lock:
            for table in self._partitioned_global.values():
                for name, info in list(table.items()):
                    if not prefix or name.startswith(prefix):
                        yield name, info

    def resolve_symbol(self, name: str, lang_hint: str | None = None) -> Optional[SymbolInfo]:
        """
        Resolve symbol by searching from the current scope stack outward,
        then check the exact global partition matching the name.

        With ``lang_hint`` (the importing file's language), namespaced
        external keys (``"{lang}:{name}"`` — including the JS/TS sibling
        language) outrank an external flat hit, but project-defined flat
        symbols always win over same-named externals (e.g. a project-local
        ``json`` module beats the stdlib stub).
        """
        stack = self._scope_stack

        # 1. Search local scopes (innermost first)
        for scope in reversed(stack):
            partition = self._get_partition_key(scope)
            lock = self._get_partition_lock(partition)
            with lock.read_lock():
                local_map = self._partitioned_local[partition].get(scope)
                if local_map and name in local_map:
                    return local_map[name]

        # 2. Flat global lookup — a project-defined (non-external) symbol wins
        #    over same-named externals. An *external* flat hit is only held as
        #    a fallback: the namespaced keys still pick the hint's own language
        #    first (the flat key is last-writer-wins across languages).
        flat_hit = self._resolve_global_flat(name)
        if flat_hit is not None and not flat_hit.is_external:
            return flat_hit

        # 3. Namespaced external keys (per-language external fallback)
        if lang_hint:
            for ns_name in _namespaced_keys(name, lang_hint):
                info = self._resolve_global(ns_name)
                if info:
                    return info
        return flat_hit

    def _resolve_global(self, name: str) -> Optional[SymbolInfo]:
        """Exact global-partition lookup for ``name``."""
        primary_partition = self._get_partition_key(name)
        lock = self._get_partition_lock(primary_partition)
        with lock.read_lock():
            global_map = self._partitioned_global[primary_partition]
            if name in global_map:
                return global_map[name]
        return None

    # Historical alias — flat lookup used by unhinted callers
    _resolve_global_flat = _resolve_global

    def resolve_symbol_strict(self, name: str, lang_hint: str | None = None) -> Optional[SymbolInfo]:
        """
        Resolve symbol with exact match only, with sentinel caching.

        Uses a failed-lookup cache (Eclipse JDT's TheNotFoundType pattern) to
        avoid repeated O(n) lookups for names known to be unresolvable.
        Call clear_failed_lookups() after registering new symbols so that
        previously-failed lookups are retried.
        """
        # Namespaced and flat lookups can disagree — key the sentinel by the
        # hinted form so a namespaced miss doesn't poison the flat lookup.
        cache_key = f"{lang_hint}:{name}" if lang_hint else name

        # Fast path: check failed-lookup cache
        with self._failed_lock:
            if cache_key in self._failed_lookups:
                return None

        result = self.resolve_symbol(name, lang_hint)

        # Cache failures
        if result is None:
            with self._failed_lock:
                self._failed_lookups.add(cache_key)

        return result

    def clear_failed_lookups(self) -> None:
        """Clear the failed-lookup sentinel cache.

        Call this after registering new symbols (e.g., after
        _register_project_symbols or _materialize_external_symbols) so
        previously-failed lookups are retried against the new symbols.
        """
        with self._failed_lock:
            self._failed_lookups.clear()
        self._invalidate_resolution_indexes()

    def resolve_symbol_dotpath(
        self, name: str, lang_hint: str | None = None
    ) -> Optional[SymbolInfo]:
        """
        Resolve a dotted symbol by progressively checking:
        1. Exact match (existing resolve_symbol)
        2. Module prefix match: "json.dumps" → check if "json" is external,
           then synthesize SymbolInfo for "json.dumps"
        """
        # 1. Exact match
        info = self.resolve_symbol(name, lang_hint)
        if info:
            return info

        # 2. Module prefix match (for external symbols)
        if "." in name:
            parts = name.split(".")
            for i in range(len(parts) - 1, 0, -1):
                prefix = ".".join(parts[:i])
                prefix_info = self.resolve_symbol(prefix, lang_hint)
                if prefix_info and prefix_info.is_external:
                    # Synthesize SymbolInfo for the sub-symbol
                    # We assume it exists if the parent module is external.
                    # Separator guard (f6ae6dea546c): a prefix synthesized for
                    # an intermediate module (e.g. `pyarrow/compute`) carries
                    # no trailing delimiter — without the guard the member
                    # append corrupts to `pyarrow/computeequal` depending on
                    # registration order.
                    sep = (
                        ""
                        if prefix_info.symbol_id.endswith(("/", "."))
                        else "."
                    )
                    return SymbolInfo(
                        symbol_id=f"{prefix_info.symbol_id}{sep}{'.'.join(parts[i:])}",
                        symbol_type="external",
                        scope_path=prefix_info.scope_path,
                        is_external=True
                    )

        # 2b. Slash-subpath prefix match — npm `@scope/pkg/sub`, go `pkg/sub`,
        # cargo module paths. Import specifiers address package *roots* plus a
        # subpath, but dep introspection only registers the root module.
        # `@scope` alone is never a package — scoped names need ≥2 segments.
        if "/" in name:
            parts = name.split("/")
            min_prefix = 2 if name.startswith("@") else 1
            for i in range(len(parts) - 1, min_prefix - 1, -1):
                prefix = "/".join(parts[:i])
                prefix_info = self.resolve_symbol(prefix, lang_hint)
                if prefix_info and prefix_info.is_external:
                    # Same separator guard as the dotpath branch
                    # (f6ae6dea546c): `pkg/sub` + `x` must not become
                    # `pkg/subx` when the intermediate prefix was synthesized.
                    sep = "" if prefix_info.symbol_id.endswith("/") else "/"
                    return SymbolInfo(
                        symbol_id=f"{prefix_info.symbol_id}{sep}{'/'.join(parts[i:])}",
                        symbol_type="external",
                        scope_path=prefix_info.scope_path,
                        is_external=True,
                    )

        # 2c. Hyphen/underscore first-segment variant — cargo manifests declare
        # `tauri-plugin-shell` while Rust code writes `use tauri_plugin_shell`.
        first, _sep, rest = name.partition(".")
        if "_" in first or "-" in first:
            for variant in (first.replace("_", "-"), first.replace("-", "_")):
                if variant == first:
                    continue
                variant_info = self.resolve_symbol(variant, lang_hint)
                if variant_info and variant_info.is_external:
                    return SymbolInfo(
                        symbol_id=f"{variant_info.symbol_id}{rest}" if rest else variant_info.symbol_id,
                        symbol_type="external",
                        scope_path=variant_info.scope_path,
                        is_external=True,
                    )

        return None

    @property
    def global_symbol_count(self) -> int:
        """Return the number of unique global symbols across all partitions.

        Counts distinct ``symbol_id``s: externals register under both a flat
        and a ``"{lang}:{name}"`` key sharing one id, and project symbols
        under FQN variants — a raw key count would report ~2x for externals.

        Note: Under concurrent access, this count is an approximation
        as partition locks are acquired sequentially, not atomically.
        """
        with self._global_lock:
            partitions = list(self._partitioned_global.keys())
        seen: set[str] = set()
        for part in partitions:
            lock = self._get_partition_lock(part)
            with lock.read_lock():
                for info in self._partitioned_global[part].values():
                    seen.add(info.symbol_id)
        return len(seen)

    def get_global_symbols(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Serialize global symbol partitions."""
        with self._global_lock:
            partitions = list(self._partitioned_global.keys())
            
        serialized = {}
        for part in partitions:
            lock = self._get_partition_lock(part)
            with lock.read_lock():
                serialized[part] = {
                    name: {
                        "symbol_id": info.symbol_id,
                        "symbol_type": info.symbol_type,
                        "scope_path": info.scope_path,
                        "is_external": info.is_external,
                        "is_heuristic": info.is_heuristic
                    }
                    for name, info in self._partitioned_global[part].items()
                }
        return serialized

    def load_global_symbols(self, data: dict[str, dict[str, dict[str, Any]]]) -> None:
        """Load global symbol partitions from serialized data."""
        with self._global_lock:
            for part, symbols_map in data.items():
                lock = self._get_partition_lock(part)
                with lock.write_lock():
                    self._partitioned_global[part] = {
                        name: SymbolInfo(
                            symbol_id=info["symbol_id"],
                            symbol_type=info["symbol_type"],
                            scope_path=info["scope_path"],
                            is_external=info.get("is_external", False),
                            is_heuristic=info.get("is_heuristic", False)
                        )
                        for name, info in symbols_map.items()
                    }
        self._invalidate_resolution_indexes()

